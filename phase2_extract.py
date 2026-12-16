#!/usr/bin/env python3
"""
Phase 2: Event and Entity Extraction with Grok API
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import time
import threading
from pathlib import Path

from src.utils.config import load_config, get_paths
from src.utils.observe import observe, observe_error, observe_warn, observe_warn_counted
from src.utils.logger import setup_logging
from src.utils.chunked_extract import ChunksDropped
from src.utils.stop_cause import RecordCorrupt
from src.grok_client import GrokClient, BatchModeCollecting, current_book
from src.extraction.events import extract_events
from src.extraction.external_maps import import_maps

from src.dedup.find_duplicate_people import generate_duplicate_report
from src.dedup.find_related_groups import generate_related_groups_report

# ---------------------------------------------------------------------------
# Stage helpers
# ---------------------------------------------------------------------------


def _count_entity_dir(d: Path) -> int:
    """Count persisted record files in an entity dir, excluding index/report/queue/hidden files.
    Fail-safe: returns 0 if the dir is missing/unreadable."""
    # Non-record artifacts written into entity dirs by the analysis (step 5/5) and the later dedup
    # pass — must NOT be counted as records (they inflate the count, WARNING-2 from review).
    _skip_stems = {
        "index",
        "duplicate_report",
        "related_groups_report",
        "not_duplicates",
        "not_related",
        "not_people",
        "review_queue",
        "coords",
        "surname_frequency_suggestions",
    }
    try:
        if not d.is_dir():
            return 0
        n = 0
        for f in d.glob("*.json"):
            stem = f.stem
            if stem in _skip_stems or stem.startswith(".") or stem.endswith("_report"):
                continue
            n += 1
        return n
    except Exception:  # noqa: BLE001 - counting must never break the run
        return 0


def _log_phase2_summary(output_root: Path, logger) -> dict:
    """Emit ONE end-of-run OBSERV line with the persisted record count per entity type, so a
    zero-output bug (the optional-entity-zero / people-bio-zero class) is visible immediately
    instead of via log archaeology. Fail-safe: a summary error must never abort Phase 2.

    Returns the counts dict (also used by tests)."""
    try:
        output_root = Path(output_root)
        counts: dict[str, int] = {}
        # Events live per-chapter under content/<book>/*-event.json (not a flat dir).
        try:
            counts["events"] = sum(
                1 for _ in (output_root / "content").rglob("*-event.json")
            )
        except Exception:  # noqa: BLE001
            counts["events"] = 0
        # File-per-record entity dirs (singular source_section dir name is intentional).
        # NOTE: 'supplemental' is intentionally NOT counted — supplemental material persists into
        # bibliography + event sub-events, never its own record dir, so it is structurally always 0
        # (WARNING-1 from review: flagging it as a zero cried wolf every run).
        core_types = ("events", "people", "places", "dates")
        for name in (
            "people",
            "places",
            "dates",
            "people_groups",
            "maps",
            "images",
            "bibliography",
            "source_section",
            "casualties",
            "weather",
            "equipment",
            "logistics",
        ):
            if name == "source_section":
                # Records live under content/<book>/source_section/ (src/utils/source_sections);
                # counting output/source_section reported a false 0.
                from src.utils.source_sections import iter_section_files

                counts[name] = sum(1 for _ in iter_section_files(output_root))
            else:
                counts[name] = _count_entity_dir(output_root / name)

        summary = " ".join(f"{k}={v}" for k, v in counts.items())
        observe("phase2", "summary", status="ok", **counts)
        # Make a zero LOUD only for CORE types (events/people/places/dates) that should essentially
        # never be 0 on a real run — this is the "zero = probable bug" signal. Optional types
        # (maps/images/casualties/weather/equipment/logistics/people_groups) are legitimately 0 for
        # many chapters, so their zeros are reported at INFO to avoid crying wolf (SUGGESTION-1).
        core_zeros = [k for k in core_types if counts.get(k, 0) == 0]
        if core_zeros:
            observe_warn(
                "phase2",
                "summary.zero",
                zero_scope="core",
                entity_types=",".join(core_zeros),
                note="0 persisted for a core type: probable bug, verify the extraction",
            )
        optional_zeros = [
            k for k, v in counts.items() if v == 0 and k not in core_types
        ]
        _report_optional_outcomes(counts, optional_zeros, logger)
        return counts
    except Exception as e:  # noqa: BLE001 - summary must never break the run
        observe_error("phase2", "summary", reason=type(e).__name__)
        return {}


def _report_optional_outcomes(counts: dict, optional_zeros: list, logger) -> None:
    """Optional types at 0: FAILED (its extractor raised this run) -> one actionable error alert;
    otherwise INFO (legitimately empty for many chapters). A type with records AND errors is
    reported as partial."""
    errors = _outstanding_optional_errors()
    failed = [k for k in optional_zeros if errors.get(k)]
    empty = [k for k in optional_zeros if not errors.get(k)]
    if failed:
        observe_error(
            "phase2",
            "optional_failed",
            entity_types=",".join(failed),
            errors=",".join(f"{k}:{errors[k]}" for k in failed),
            note=(
                "0 records persisted because the extractor raised, not because the text has "
                "none; the OBSERV optional.persisted lines in this task's log give "
                "the cause - fix it and re-run Phase 2 for the book (failed events are not marked "
                "processed, so they are retried)"
            ),
        )
    partial = [k for k, n in errors.items() if n and counts.get(k, 0) > 0]
    if partial:
        observe_warn(
            "phase2",
            "optional_partial",
            entity_types=",".join(partial),
            errors=",".join(f"{k}:{errors[k]}" for k in partial),
            note=(
                "some events' extraction raised (see the OBSERV optional.persisted lines); "
                "those events are retried on the next Phase 2 run for the book"
            ),
        )
    if empty:
        observe(
            "phase2",
            "summary.zero",
            status="ok",
            zero_scope="optional",
            entity_types=",".join(empty),
            note="0 persisted, no extractor errors: expected for some chapters",
        )


def _apply_chapter_scope(parsed_files, chapters, logger):
    """``PHASE2_CHAPTERS`` ("chapter8full,chapter9"): run only these chapters of the scoped book
    (a book-scoped run otherwise re-extracts EVERY chapter's entities - a one-chapter redo would
    pay for all of them). Names are parsed-file stems without ``-parsed.json``; a name that matches
    nothing is a hard error (never silently widen or empty the run). Unset -> unchanged.
    """
    wanted = [c.strip() for c in (chapters or "").split(",") if c.strip()]
    if not wanted:
        return parsed_files
    by_name = {p.name.replace("-parsed.json", ""): p for p in parsed_files}
    missing = [c for c in wanted if c not in by_name]
    if missing:
        logger.error(
            "PHASE2_CHAPTERS %s matched no parsed file (have: %s) — aborting",
            missing,
            ", ".join(sorted(by_name)[:20]),
        )
        raise SystemExit(2)
    logger.info(
        "Scoped to chapters %s: %d of %d parsed files",
        wanted,
        len(wanted),
        len(parsed_files),
    )
    return [by_name[c] for c in wanted]


def _apply_scope_guard(parsed_files, book, expected_count, content_root, logger):
    """Scope ``parsed_files`` by book, then enforce the shared run-scope contract.

    The ``--book`` filter restricts to one book (unknown book is a hard error).
    Count/ceiling enforcement is delegated to the shared, UNOVERRIDABLE
    :func:`src.utils.run_scope_guard.enforce_scope` so Phase 2 and Phase 3 share
    one rule that no local flag can disable.

    Returns the (possibly filtered) list. Raises SystemExit on mismatch.
    """
    from src.utils.run_scope_guard import ScopeMismatchError, enforce_scope

    total = len(parsed_files)

    recorded_expected = None
    if book:
        book_dir = content_root / book
        scoped = [p for p in parsed_files if p.is_relative_to(book_dir)]
        if not scoped:
            logger.error(
                "--book %r matched 0 of %d parsed files under %s — aborting "
                "(refusing to fall through to a whole-corpus run).",
                book,
                total,
                content_root,
            )
            raise SystemExit(2)
        logger.info(
            "Scoped to book %r: %d of %d parsed files", book, len(scoped), total
        )
        parsed_files = scoped

        # INDEPENDENT source-of-truth: the count Phase 1 recorded for this book (NOT a re-glob
        # of what we just scoped). enforce_scope reconciles our ACTUAL work-set against it and
        # fails loud only on FAN-OUT (actual > recorded; processing more than Phase 1 produced).
        # A full run == recorded and an incremental resume < recorded both pass. None (not
        # recorded) → magic-50 fallback.
        try:
            from src.utils.run_scope import read_scope

            output_root = content_root.parent  # output/content -> output
            recorded_expected = read_scope(output_root, book)
            if recorded_expected is not None:
                logger.info(
                    "Run-scope: recorded Phase-1 section_count=%d for book %r",
                    recorded_expected,
                    book,
                )
        except Exception as _e:  # noqa: BLE001 - never block on the read
            # A corrupt/unreadable run_scope record silently DOWNGRADES the scope guard to the
            # weaker magic-50 fallback (recorded_expected stays None). That must be VISIBLE — a
            # downgraded guard is exactly when a fan-out bug could slip through unnoticed.
            observe_warn(
                "run_scope",
                "read_failed",
                book=book,
                err=_e,
                note=(
                    "scope guard DOWNGRADED to the magic-50 fallback (recorded Phase-1 count "
                    "unavailable); check the Phase 1 scope record"
                ),
            )

    try:
        enforce_scope(
            actual=len(parsed_files),
            expected=expected_count,
            recorded_expected=recorded_expected,
            label="Phase 2 chapters",
            logger=logger,
        )
    except ScopeMismatchError as e:
        raise SystemExit(e.exit_code) from e
    return parsed_files


def _complete_metadata(base_dir, paths, logger, batch_mode=False):
    """Step 0: Complete any incomplete metadata."""
    try:
        from scripts.complete_metadata_with_grok import (
            is_metadata_incomplete,
            extract_metadata_with_grok,
        )
        import yaml

        content_dir = base_dir / "contentrepository"
        meta_files = list(content_dir.glob("**/*-meta.yaml"))

        incomplete_count = 0
        updated_count = 0

        for meta_file in meta_files:
            with open(meta_file, "r", encoding="utf-8") as f:
                metadata = yaml.safe_load(f)

            if is_metadata_incomplete(metadata):
                incomplete_count += 1
                logger.info("  Completing: %s", meta_file.relative_to(content_dir))

                grok_client = GrokClient(paths["api_cache"], batch_mode=batch_mode)
                updated_metadata = extract_metadata_with_grok(
                    meta_file.parent, metadata, grok_client
                )

                if updated_metadata != metadata:
                    with open(meta_file, "w", encoding="utf-8") as f:
                        yaml.dump(
                            updated_metadata,
                            f,
                            default_flow_style=False,
                            sort_keys=False,
                        )
                    logger.info(
                        "    ✓ Updated: %s", updated_metadata.get("chapter_title")
                    )
                    updated_count += 1

        if incomplete_count > 0:
            logger.info(
                "  Completed %d/%d metadata file(s)", updated_count, incomplete_count
            )
        else:
            logger.info("  ✓ All metadata complete")

    except Exception as e:
        logger.warning("  Metadata completion failed: %s", e)
        logger.warning("  Continuing with existing metadata...")


def _is_processed(output_root: Path, entity_type: str, event_name: str) -> bool:
    """Check if an event file has already been processed for this entity type."""
    marker = output_root / entity_type / ".processed_events.json"
    if not marker.exists():
        return False
    return event_name in set(json.loads(marker.read_text()))


def _write_marker(path: Path, data: object) -> None:
    """Write a Phase 2 bookkeeping marker (processed / dropped-event lists; not a record): atomic
    (temp + replace), so a crash never leaves a half-written marker."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def _mark_processed(output_root: Path, entity_type: str, event_name: str) -> None:
    """Record that an event file has been processed for this entity type."""
    marker = output_root / entity_type / ".processed_events.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    processed = set(json.loads(marker.read_text())) if marker.exists() else set()
    processed.add(event_name)
    _write_marker(marker, sorted(processed))


_DROP_KIND = "chunk_drop"
_DROP_NOTE = "dropped, needs review"


def _drop_key(output_root: Path, entity_type: str, event_name: str) -> str:
    """The held-item key of an event's dropped chunks: book + event file + entity type."""
    book = os.environ.get("BOOK_NAME", "") or output_root.name
    return f"{book}/{event_name}/{entity_type}"


def _drop_notes_file(output_root: Path, entity_type: str) -> Path:
    return output_root / entity_type / ".dropped_events.json"


def _read_drop_notes(output_root: Path, entity_type: str) -> dict:
    marker = _drop_notes_file(output_root, entity_type)
    try:
        notes = json.loads(marker.read_text()) if marker.exists() else {}
    except (OSError, ValueError):
        return {}
    return notes if isinstance(notes, dict) else {}


def _unmark_processed(output_root: Path, entity_type: str, event_name: str) -> None:
    marker = output_root / entity_type / ".processed_events.json"
    if marker.exists():
        processed = set(json.loads(marker.read_text()))
        processed.discard(event_name)
        _write_marker(marker, sorted(processed))


def _dropped_hold(output_root: Path, entity_type: str, event_name: str) -> bool:
    """True when the event's dropped chunks are HELD for review (never re-asked). An event whose
    hold a person released is un-stamped, so it is extracted again."""
    from src.utils import item_attempts

    notes = _read_drop_notes(output_root, entity_type)
    if event_name not in notes:
        return False
    if item_attempts.is_held(
        _DROP_KIND, _drop_key(output_root, entity_type, event_name)
    ):
        return True
    notes.pop(event_name)
    _write_marker(_drop_notes_file(output_root, entity_type), notes)
    _unmark_processed(output_root, entity_type, event_name)
    return False


def _skip_event(
    output_root: Path, entity_type: str, event_name: str, reprocess: bool
) -> bool:
    """True when the event needs no extraction for the entity: held for review after repeated
    dropped chunks, or already processed (unless a reprocess is forced)."""
    if _dropped_hold(output_root, entity_type, event_name):
        return True
    return not reprocess and _is_processed(output_root, entity_type, event_name)


def _mark_extracted(output_root: Path, entity_type: str, event_name: str) -> None:
    """The event extracted fully: stamp it processed; an earlier dropped-chunk count restarts."""
    _mark_processed(output_root, entity_type, event_name)
    _drop_recovered(output_root, entity_type, event_name)


def _drop_recovered(output_root: Path, entity_type: str, event_name: str) -> None:
    """The event extracted fully: an earlier dropped-chunk failure count restarts."""
    from src.utils import item_attempts

    item_attempts.record_success(
        _DROP_KIND, _drop_key(output_root, entity_type, event_name)
    )


def _on_chunks_dropped(output_root, entity_type, event_file, exc, logger) -> None:
    """Chunks of an entity type were not extracted (the per-event alert was sent by
    ``raise_if_dropped``). Count the failed run; at the limit the event is stamped processed for
    the entity with a "dropped, needs review" note (``item_attempts`` alerts once) instead of being
    retried forever. Below the limit it stays unprocessed and the next run retries it.
    """
    from src.utils import item_attempts

    key = _drop_key(output_root, entity_type, event_file.name)
    item_attempts.record_failure(
        _DROP_KIND,
        key,
        str(exc),
        details={
            "book": key.split("/", 1)[0],
            "event": event_file.name,
            "entity": entity_type,
        },
    )
    if item_attempts.is_held(_DROP_KIND, key):
        notes = _read_drop_notes(output_root, entity_type)
        notes[event_file.name] = _DROP_NOTE
        _write_marker(_drop_notes_file(output_root, entity_type), notes)
        _mark_processed(output_root, entity_type, event_file.name)
        logger.warning(
            "    %s of %s: %s (held, not retried)",
            entity_type,
            event_file.name,
            _DROP_NOTE,
        )
        return
    _observe_optional_error(logger, entity_type, str(event_file), exc)


def _observe_optional_error(logger, entity, event_name, exc):
    """Emit `OBSERV optional.persisted` warning when an OPTIONAL extractor raised, and
    count it per entity so the end-of-run summary can tell "0 because it failed" from "0, nothing
    in the text" (_log_phase2_summary).

    Without this, a crashed extractor is logged only as a generic error and the end-of-run summary
    reads the entity's 0 persisted records as a LEGITIMATE empty — exactly the swallowed-alert shape
    the audit targets. Fail-safe: never raises (observability must not compound the failure).
    """
    try:
        with _OPTIONAL_ERRORS_LOCK:
            _OPTIONAL_ERRORS[(entity, event_name)] = (
                _OPTIONAL_ERRORS.get((entity, event_name), 0) + 1
            )
        observe_warn_counted(
            "optional",
            "persisted",
            key=(entity,),
            entity=entity,
            event_file=event_name,
            error=type(exc).__name__,
            note="an optional extractor raised for this event; it is retried on the next "
            "Phase 2 run and the end-of-run summary raises one alert for the entity",
        )
    except Exception:  # noqa: BLE001 - never let telemetry mask the real error
        pass


# Optional-extractor failures OUTSTANDING this process ({(entity, event): count}); an event that
# later succeeds (the batch retrieve pass, a retry) is cleared, so only unresolved failures reach
# _log_phase2_summary.
_OPTIONAL_ERRORS: dict = {}
_OPTIONAL_ERRORS_LOCK = threading.Lock()


def _observe_optional_ok(entity, event_name):
    """The event's optional extraction succeeded: an earlier failure of it is resolved."""
    with _OPTIONAL_ERRORS_LOCK:
        _OPTIONAL_ERRORS.pop((entity, event_name), None)


def _outstanding_optional_errors() -> dict:
    """{entity: number of events whose last attempt failed}."""
    with _OPTIONAL_ERRORS_LOCK:
        keys = list(_OPTIONAL_ERRORS)
    out: dict = {}
    for entity, _event in keys:
        out[entity] = out.get(entity, 0) + 1
    return out


def _extract_optional_entities(
    event_file, parsed_file, grok_client, paths, config, logger, supplemental=True
):
    """Run optional entity extractors (weather, equipment, logistics, casualties, supplemental) for a single event file."""
    output_root = paths["output_root"]

    _extract_weather(event_file, parsed_file, grok_client, output_root, config, logger)
    _extract_equipment(event_file, grok_client, output_root, config, logger)
    _extract_logistics(event_file, grok_client, output_root, config, logger)
    _extract_casualties(event_file, grok_client, output_root, config, logger)
    if supplemental:
        _extract_supplemental(event_file, grok_client, output_root, config, logger)


def _extract_weather(event_file, parsed_file, grok_client, output_root, config, logger):
    if not config.get("weather", {}).get("enabled", False):
        return
    try:
        from src.extraction.weather_central import extract_weather_central

        result = extract_weather_central(
            event_file=event_file,
            weather_dir=output_root / "weather",
            grok_client=grok_client,
            places_dir=output_root / "places",
            parsed_file=parsed_file,
            fetch_api=config.get("weather", {}).get("fetch_api_data", False),
            max_retries=3,
        )
        if result:
            logger.info("    ✓ Weather updated")
        observe(
            "optional",
            "persisted",
            status="ok",
            entity="weather",
            event_=event_file.name,
            persisted=bool(result),
        )
        _observe_optional_ok("weather", str(event_file))
    except RecordCorrupt:
        raise  # an unreadable index/registry holds the book (one alert per file)
    except ValueError as e:
        logger.error("    Weather config error for %s: %s", event_file.name, e)
        _observe_optional_error(logger, "weather", str(event_file), e)
    except (OSError, IOError) as e:
        logger.error("    Weather file I/O error for %s: %s", event_file.name, e)
        _observe_optional_error(logger, "weather", str(event_file), e)
    except BatchModeCollecting:
        observe(
            "optional",
            "collecting",
            status="ok",
            entity="weather",
            event_=event_file.name,
        )
    except Exception as e:  # pylint: disable=broad-except
        logger.error("    Error extracting weather from %s: %s", event_file.name, e)
        _observe_optional_error(logger, "weather", str(event_file), e)


def _extract_equipment(event_file, grok_client, output_root, config, logger):
    if not config.get("equipment", {}).get("enabled", False):
        return
    try:
        from src.extraction.equipment import extract_equipment_from_event

        equipment_files = extract_equipment_from_event(
            event_file=event_file,
            output_dir=output_root / "equipment",
            grok_client=grok_client,
            output_root=output_root,
            enable_enrichment=config.get("equipment", {}).get(
                "enable_enrichment", False
            ),
        )
        if equipment_files:
            logger.info("    ✓ Equipment: %d file(s)", len(equipment_files))
        observe(
            "optional",
            "persisted",
            status="ok",
            entity="equipment",
            event_=event_file.name,
            count=len(equipment_files or []),
        )
        _observe_optional_ok("equipment", str(event_file))
    except RecordCorrupt:
        raise  # an unreadable index/registry holds the book (one alert per file)
    except json.JSONDecodeError as e:
        logger.error("    Equipment JSON parse error for %s: %s", event_file.name, e)
        _observe_optional_error(logger, "equipment", str(event_file), e)
    except (OSError, IOError) as e:
        logger.error("    Equipment file I/O error for %s: %s", event_file.name, e)
        _observe_optional_error(logger, "equipment", str(event_file), e)
    except BatchModeCollecting:
        observe(
            "optional",
            "collecting",
            status="ok",
            entity="equipment",
            event_=event_file.name,
        )
    except Exception as e:  # pylint: disable=broad-except
        logger.error("    Error extracting equipment from %s: %s", event_file.name, e)
        _observe_optional_error(logger, "equipment", str(event_file), e)


def _optional_due(entity, event_file, output_root, config) -> bool:
    """The optional extractor is on and this event is not already processed for it."""
    if not config.get(entity, {}).get("enabled", False):
        return False
    from src.utils.config import should_reprocess

    return not _skip_event(
        output_root, entity, event_file.name, should_reprocess(entity)
    )


def _optional_done(entity, event_file, output_root, logger, result) -> None:
    """Log, stamp and observe a completed optional extraction."""
    if result:
        logger.info("    ✓ %s updated", entity.capitalize())
    observe(
        "optional",
        "persisted",
        status="ok",
        entity=entity,
        event_=event_file.name,
        count=(len(result) if hasattr(result, "__len__") else (1 if result else 0)),
    )
    _mark_extracted(output_root, entity, event_file.name)
    _observe_optional_ok(entity, str(event_file))


def _run_optional_extractor(entity, event_file, output_root, config, logger, run):
    """One optional per-event extractor (logistics, casualties): gated by its config switch and
    processed marker; ``run()`` extracts and returns the records. ONE error policy for every
    optional extractor: a dropped chunk is handled by ``_on_chunks_dropped`` (never stamped done
    below the attempt limit), a corrupt index holds the book, anything else is alerted and the
    event is left unstamped so the next run retries."""
    if not _optional_due(entity, event_file, output_root, config):
        return
    label = entity.capitalize()
    try:
        _optional_done(entity, event_file, output_root, logger, run())
    except RecordCorrupt:
        raise  # an unreadable index/registry holds the book (one alert per file)
    except ChunksDropped as e:
        _on_chunks_dropped(output_root, entity, event_file, e, logger)
    except BatchModeCollecting:
        observe(
            "optional",
            "collecting",
            status="ok",
            entity=entity,
            event_=event_file.name,
        )
    except Exception as e:  # pylint: disable=broad-except
        kind = (
            "JSON parse"
            if isinstance(e, json.JSONDecodeError)
            else "file I/O" if isinstance(e, OSError) else "extraction"
        )
        logger.error("    %s %s error for %s: %s", label, kind, event_file.name, e)
        _observe_optional_error(logger, entity, str(event_file), e)


def _extract_logistics(event_file, grok_client, output_root, config, logger):
    def _run():
        from src.extraction.logistics import extract_logistics_from_event

        return extract_logistics_from_event(
            event_file=event_file, output_root=output_root, grok_client=grok_client
        )

    _run_optional_extractor("logistics", event_file, output_root, config, logger, _run)


def _extract_casualties(event_file, grok_client, output_root, config, logger):
    def _run():
        from src.extraction.casualties import extract_casualties

        return extract_casualties(
            event_file=event_file, output_root=output_root, grok_client=grok_client
        )

    _run_optional_extractor("casualties", event_file, output_root, config, logger, _run)


def _extract_supplemental(event_file, grok_client, output_root, config, logger):
    if not config.get("supplemental_material", {}).get("enabled", False):
        return
    from src.utils.config import should_reprocess

    # Skip already-processed endnotes so a retrieve re-run doesn't re-fetch EVERY
    # endnote (slow per-endnote HTTP fetches to ibiblio) from scratch. Without
    # this guard + the _mark_processed below, supplemental never converged on a
    # --retrieve-only re-run (every endnote re-processed each time).
    if not should_reprocess("supplemental") and _is_processed(
        output_root, "supplemental", event_file.name
    ):
        return
    try:
        from src.extraction.supplemental import extract_supplemental

        result = extract_supplemental(
            event_file=event_file,
            grok_client=grok_client,
            output_root=output_root,
        )
        if result:
            logger.info("    ✓ Supplemental updated")
        _mark_processed(output_root, "supplemental", event_file.name)
        _observe_optional_ok("supplemental", str(event_file))
    except RecordCorrupt:
        raise  # an unreadable index/registry holds the book (one alert per file)
    except json.JSONDecodeError as e:
        logger.error("    Supplemental JSON parse error for %s: %s", event_file.name, e)
        _observe_optional_error(logger, "supplemental", str(event_file), e)
    except (OSError, IOError) as e:
        logger.error("    Supplemental file I/O error for %s: %s", event_file.name, e)
        _observe_optional_error(logger, "supplemental", str(event_file), e)
    except BatchModeCollecting:
        logger.debug("    Batch collecting (supplemental): %s", event_file.name)
    except Exception as e:  # pylint: disable=broad-except
        logger.error(
            "    Error extracting supplemental from %s: %s", event_file.name, e
        )
        _observe_optional_error(logger, "supplemental", str(event_file), e)


def _extract_images(output_root, config, logger):
    """Extract images from source material."""
    if not config.get("images", {}).get("enabled", True):
        return

    logger.info("[phase2 step 3/5] Extracting images from source material")
    try:
        from src.extraction.images import extract_images

        img_config = config.get("images", {})
        storage = img_config.get("image_storage_path")
        storage_path = Path(storage) if storage else None

        extract_images(
            output_dir=output_root,
            places_dir=output_root / "places",
            dates_dir=output_root / "dates",
            download=img_config.get("download", True),
            image_storage_path=storage_path,
        )
    except RecordCorrupt:
        raise  # an unreadable index holds the book (alerted once per file)
    except Exception as e:
        logger.error("  Error extracting images: %s", e)


def _extract_external_maps(base_dir, grok_client, paths, config, logger):
    """Import external maps from the LOCAL corpus (external_maps.yaml).

    OpenSERP (live web map search) is NOT done here — it is Phase 3 only, so that
    OpenSERP/NAT come up exactly once (in Phase 3) and Phase 2 stays limited to
    Grokipedia/Wikipedia + local-corpus work. This step imports only the
    local-file maps that are part of the imported corpus.
    """
    if not config.get("external_maps", {}).get("enabled", False):
        return

    # Import from the local corpus YAML if it exists (no internet / no OpenSERP).
    yaml_path = base_dir / "external_maps.yaml"
    if yaml_path.exists():
        logger.info(
            "[phase2 step 3/5] Importing local corpus maps (external_maps.yaml)"
        )
        try:
            yaml_imported = import_maps(
                yaml_path=yaml_path,
                output_dir=paths["output_root"] / "external_maps",
                places_dir=paths["output_root"] / "places",
                dates_dir=paths["output_root"] / "dates",
                storage_backend=config.get("external_maps", {}).get(
                    "storage_backend", "filesystem"
                ),
                allowed_licenses=config.get("external_maps", {}).get(
                    "allowed_licenses"
                ),
            )
            logger.info("  ✓ Imported %d maps from local corpus YAML", yaml_imported)
        except Exception as e:
            logger.error("  Error importing from YAML: %s", e)


def _local_referential_enforce(output_root, logger) -> None:
    """Referential end-of-phase enforcement on a LOCAL output tree (non-ECS run). Never raises."""
    try:
        from src.utils.referential_integrity import run_for_phase as _ref_enforce

        _ref_enforce(output_root, phase="Phase 2")
    except Exception as _e:  # noqa: BLE001
        logger.warning("referential-integrity enforcement skipped: %s", _e)
        # Canonical, greppable: the audit did NOT run (not measured != clean).
        observe_warn(
            "integrity", "local_audit", phase="Phase 2", error=type(_e).__name__
        )


def _event_file_sub_events(data: object) -> list:
    """Sub-events of a loaded event file.

    The canonical shape (written by ``src.extraction.events``) nests them under
    ``{"Event": {"Sub-events": [...]}}``; a bare top-level ``Sub-events`` is accepted as a
    legacy fallback. Reading only the top level made EVERY healthy event file look empty,
    which triggered a cache-clearing re-extraction that minted NEW Sub-eventIDs and left
    the first pass's entity mentions dangling (provenance break).
    """
    if not isinstance(data, dict):
        return []
    event = data.get("Event")
    if isinstance(event, dict) and isinstance(event.get("Sub-events"), list):
        return event["Sub-events"]
    legacy = data.get("Sub-events")
    return legacy if isinstance(legacy, list) else []


def _event_file_needs_retry(event_file: Path) -> bool:
    """Check if event file is missing, empty, or has no sub-events."""
    if not event_file.exists():
        return True
    try:
        with open(event_file, "r", encoding="utf-8") as f:
            return not _event_file_sub_events(json.load(f))
    except Exception as e:  # pylint: disable=broad-exception-caught
        # Loud, not silent: an unreadable event file is retried (re-extracted), which
        # re-mints Sub-eventIDs — the operator must be able to see why.
        observe_warn(
            "phase2",
            "event_file_unreadable",
            file=event_file.name,
            error=type(e).__name__,
        )
        return True


def _retry_missing_events(parsed_files, grok_client, logger):
    """Retry any parsed files that are missing or empty event files.

    NO-OP in batch (submit-only) mode: after the collection pass every chapter legitimately has no
    event file yet — the results arrive only after ``submit_batch`` + the batch re-run. Re-calling
    ``extract_events`` here would re-add the identical request_ids to the BatchCollector (dropped as
    duplicates -> ``OBSERV batch.duplicate_request_id_dropped`` + a false ``✗ Retry failed`` ERROR on
    a perfectly healthy run) and can never succeed pre-submit. The live (non-batch) path, where a
    cache-clear-and-retry can actually recover a transient miss, is unchanged.
    """
    if getattr(grok_client, "batch_mode", False):
        logger.debug(
            "Skipping missing-event retry in batch mode "
            "(events are fulfilled by submit_batch + re-run, not an inline retry)"
        )
        return 0, 0

    missing_events = []
    for parsed_file in sorted(parsed_files):
        event_file = parsed_file.parent / parsed_file.name.replace(
            "-parsed.json", "-event.json"
        )
        if _event_file_needs_retry(event_file):
            if event_file.exists():
                logger.warning("  Empty event file (0 sub-events): %s", event_file.name)
            missing_events.append(parsed_file)

    if not missing_events:
        return 0, 0

    logger.warning("\n%d file(s) missing event files", len(missing_events))
    logger.info("Retrying with cache cleared...")

    retried = 0
    retry_failed = 0
    for parsed_file in missing_events:
        logger.info("Retrying: %s", parsed_file.name)
        current_book.set(parsed_file.parent.name)

        # Clear this chapter's cached event response
        from src.extraction.events import create_event_prompt

        with open(parsed_file, "r", encoding="utf-8") as f:
            parsed_data = json.load(f)
        prompt = create_event_prompt(parsed_data)
        if prompt:
            from src.utils.prompt_loader import get_system_prompt

            # the key the answer is cached under includes the system prompt and the model: a
            # prompt-only key never matched, so the "retry with cache cleared" replayed the
            # same cached answer
            grok_client.clear_cache_entry(
                prompt,
                cache_type="events",
                system_prompt=get_system_prompt("events"),
                book=parsed_file.parent.name,
            )

        try:
            output_file = extract_events(
                parsed_file=parsed_file,
                grok_client=grok_client,
                output_dir=parsed_file.parent,
            )
            if output_file:
                logger.info("  ✓ Generated: %s", output_file.name)
                retried += 1
            else:
                logger.warning("  ⏭ Skipped (footnotes only)")
        except Exception as e:
            logger.error("  ✗ Retry failed: %s", e)
            retry_failed += 1

    return retried, retry_failed


def _run_source_section_enrichment(output_root, grok_client, logger):
    """Phase-2 source_section enrichment: derive section summary + operation label, then fetch
    Grokipedia/Wikipedia reference articles + Wikipedia media. Fail-safe (never aborts phase2).
    """
    logger.info(
        "[phase2 step 4b/5] Source-section enrichment (summary + operation + Grok/Wiki)"
    )
    try:
        from src.extraction.source_section import enrich_all_source_sections

        n = enrich_all_source_sections(output_root, grok_client)
        logger.info("  ✓ Enriched %d source section(s)", n)
    except Exception as e:  # noqa: BLE001
        logger.error("  ✗ Source-section enrichment failed: %s", e)


def _run_analysis(output_root, logger):
    """Run duplicate detection and group analysis."""
    # Provenance repair before the audit: related-equipment stubs written without a mention
    try:
        from src.extraction.equipment import backfill_stub_mentions

        backfill_stub_mentions(output_root / "equipment")
    except Exception as e:  # noqa: BLE001 - repair must not abort the analysis
        logger.error("  ✗ Equipment stub provenance backfill failed: %s", e)
    # People duplicates
    logger.info("[phase2 step 5/5] Analyzing for duplicate people")

    people_dir = output_root / "people"
    if people_dir.exists():
        try:
            duplicate_report = people_dir / "duplicate_report.json"
            generate_duplicate_report(people_dir, duplicate_report)
            logger.info("  ✓ Saved: %s", duplicate_report.name)
        except Exception as e:
            logger.error("  ✗ Duplicate detection failed: %s", e)
    else:
        logger.warning("No people directory found")

    # Related groups
    logger.info("[phase2 step 5/5] Analyzing people groups for relationships")

    groups_dir = output_root / "people_groups"
    if groups_dir.exists():
        try:
            related_report = groups_dir / "related_groups_report.json"
            generate_related_groups_report(groups_dir, related_report)
            logger.info("  ✓ Saved: %s", related_report.name)
        except Exception as e:
            logger.error("  ✗ Related groups analysis failed: %s", e)
    else:
        logger.warning("No people groups directory found")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _warn_unwritten_notes(parsed_files, config, skip_optional):
    """One warning per run when footnotes exist but nothing writes their notes-event: the
    supplemental pass (``supplemental_material.enabled``, run by the optional pass) does.
    """
    from src.extraction.footnote_notes import observe_unwritten_notes

    enabled = config.get("supplemental_material", {}).get("enabled", False)
    if enabled and not skip_optional:
        return
    observe_unwritten_notes(
        parsed_files,
        (
            "supplemental_material is disabled"
            if not enabled
            else "the optional pass is skipped"
        ),
    )


def _extract_notes_entities(
    parsed_files,
    grok_client,
    output_root,
    config,
    paths,
    max_parallel,
    heartbeat,
    logger,
    optional=False,
):
    """Entity extraction over the chapters' ``-notes-event.json`` files (one sub-event per footnote).

    Why a step of its own: the chapter loop (``process_chapters_parallel``) starts from each
    ``-parsed.json`` and derives ONE event file from it (``<chapter>-event.json``). The notes-event
    is written by the supplemental pass, which runs AFTER that loop (the optional-extractor pass),
    and has no parsed file of its own, so no pass ever listed it: on USA-E-XChannel 445 notes
    sub-events held no person, unit, place or date. This step lists the notes-events beside the
    in-scope parsed files, so it works in the run that wrote them and in every later one (answers
    are cached; a finished one is not asked again). The optional extractors (weather, equipment,
    logistics, casualties) follow; the supplemental pass never runs on a notes-event.
    Returns (processed, failed) notes-events."""
    from src.extraction.batch_parallel import process_notes_events
    from src.extraction.footnote_notes import notes_events_of

    notes_files = notes_events_of(parsed_files)
    if not notes_files:
        return 0, 0
    results = asyncio.run(
        process_notes_events(
            notes_files, grok_client, output_root, config, max_parallel, heartbeat
        )
    )
    if optional:
        for nf in notes_files:
            current_book.set(nf.parent.name)
            _extract_optional_entities(
                nf, None, grok_client, paths, config, logger, supplemental=False
            )
    logger.info(
        "Notes-event entities: %d processed, %d failed of %d",
        results["processed"],
        results["failed"],
        len(notes_files),
    )
    return results["processed"], results["failed"]


def _retry_empty_events(parsed_files, grok_client, logger):
    """Retry the chapters whose event file is empty; returns (retried, failed). In retrieve-only
    mode (``SKIP_RETRY``) only chapters with substantial content are retried (footnotes-only
    sections legitimately have 0 sub-events)."""
    if not os.environ.get("SKIP_RETRY"):
        return _retry_missing_events(parsed_files, grok_client, logger)
    substantial = []
    for parsed_file in sorted(parsed_files):
        event_file = parsed_file.parent / parsed_file.name.replace(
            "-parsed.json", "-event.json"
        )
        if not _event_file_needs_retry(event_file):
            continue
        # Check if parsed file has enough content to warrant retry
        try:
            with open(parsed_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            paragraphs = data.get("paragraphs", [])
            if len(paragraphs) >= 3:
                substantial.append(parsed_file)
            else:
                logger.info(
                    "  Skipping %s (only %d paragraphs — likely footnotes)",
                    parsed_file.name,
                    len(paragraphs),
                )
        except Exception:
            substantial.append(parsed_file)
    if not substantial:
        logger.info("SKIP_RETRY: all empty event files are footnotes-only, skipping")
        return 0, 0
    logger.info("Retrying %d substantial empty event files", len(substantial))
    return _retry_missing_events(substantial, grok_client, logger)


def _primary_bibliography_pass(parsed_files, paths, logger):
    """The PRIMARY deterministic bibliography pass, its materialize and its reconcile."""
    from src.extraction.bibliography import extract_bibliography_deterministic

    for pf in sorted(parsed_files):
        try:
            current_book.set(pf.parent.name)
            extract_bibliography_deterministic(
                pf,
                paths["output_root"],
                book=pf.parent.name,
                chapter=pf.name.replace("-parsed.json", ""),
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(
                "Deterministic bibliography pass failed for %s: %s", pf.name, e
            )

    # Durability: in AWS mode store_bibliography_entry writes to the Dynamo index
    # only; mirror the records to local output/bibliography/*.json so the Phase-2 S3
    # sync persists them to the DURABLE system of record (S3 is authoritative, Dynamo
    # is a derived rebuildable index). This makes bibliography durable within Phase 2,
    # NOT dependent on the later dedup-phase materialization (interrupted-run safe).
    try:
        from src.extraction.bibliography import materialize_bibliography_to_local

        materialize_bibliography_to_local(paths["output_root"])
    except Exception as e:  # pylint: disable=broad-except
        logger.warning("Bibliography S3-materialize failed: %s", e)

    # Reconcile (Option B / Dynamo-deprecation): collapse any duplicate bibliography
    # records that share a match key — transient cross-Fargate writes of the same
    # citation AND legacy random-ULID files — into one canonical deterministic file,
    # unioning mentions. S3-native, no Dynamo. Fail-safe.
    try:
        from src.extraction.bibliography import reconcile_bibliography_dir

        reconcile_bibliography_dir(paths["output_root"] / "bibliography")
    except Exception as e:  # pylint: disable=broad-except
        logger.warning("Bibliography reconcile failed: %s", e)


def _run_optional_pass(parsed_files, grok_client, paths, config, logger):
    """The optional entity extractors (weather, equipment, logistics, casualties, supplemental) over
    every in-scope event file, a few at a time."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    # Scope to the SAME set the run was guarded for: derive each event file
    # from the in-scope parsed_files, never a fresh whole-corpus rglob. This
    # keeps --book / --expected-count honest for the optional extractors too
    # (CFN security review: a scoped run must not touch other books here).
    event_files = sorted(
        {
            pf.parent / pf.name.replace("-parsed.json", "-event.json")
            for pf in parsed_files
        }
    )
    event_files = [e for e in event_files if e.exists()]
    max_workers = config.get("concurrency", {}).get("max_event_files", 3)

    def _process_event(event_file):
        current_book.set(event_file.parent.name)
        parsed_file = event_file.parent / event_file.name.replace(
            "-event.json", "-parsed.json"
        )
        if not parsed_file.exists():
            parsed_file = None
        _extract_optional_entities(
            event_file, parsed_file, grok_client, paths, config, logger
        )

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(_process_event, ef) for ef in event_files]
        corrupt = None
        for future in as_completed(futures):
            try:
                future.result()
            except RecordCorrupt as e:
                corrupt = corrupt or e  # finish the other events, then hold the book
            except Exception as e:
                logger.warning("Optional extraction failed: %s", e)
        if corrupt is not None:
            raise corrupt


def _run_core_extraction(
    parsed_files,
    grok_client,
    output_root,
    config,
    paths,
    max_parallel,
    heartbeat,
    logger,
    skip_optional=False,
):
    """Run steps 1-3: parallel extraction, retry, optional entities. Returns (processed, failed)."""
    from src.extraction.batch_parallel import process_chapters_parallel

    results = asyncio.run(
        process_chapters_parallel(
            parsed_files=parsed_files,
            grok_client=grok_client,
            output_root=output_root,
            config=config,
            max_parallel=max_parallel,
            heartbeat=heartbeat,
        )
    )

    processed = results["processed"]
    failed = results["failed"]

    retried, retry_failed = _retry_empty_events(parsed_files, grok_client, logger)
    processed += retried
    failed += retry_failed

    any_optional = any(
        config.get(feature, {}).get("enabled", False)
        for feature in [
            "weather",
            "equipment",
            "logistics",
            "casualties",
            "supplemental_material",
        ]
    )

    # PRIMARY deterministic bibliography pass — writes a citable record per parsed
    # footnote/endnote with NO LLM/batch/cache, so bibliography exists the moment Phase 1
    # parses the chapter (independent of the fragile supplemental batch→cache→retrieve
    # chain). Gated ONLY on supplemental_material.enabled — NOT on the optional-batch gate
    # — because its whole purpose is to run as a primary step every pass; it is idempotent
    # (dedups by title/verbatim), so safe in the batch-collect submit pass AND the retrieve
    # re-run. The LLM supplemental step (optional block below) is an enrichment overlay on
    # these records. Scoped to the in-run parsed_files (never a whole-corpus rglob).
    if config.get("supplemental_material", {}).get("enabled", False):
        _primary_bibliography_pass(parsed_files, paths, logger)

    if any_optional and not skip_optional:
        _run_optional_pass(parsed_files, grok_client, paths, config, logger)

    _warn_unwritten_notes(parsed_files, config, skip_optional)
    notes_done, notes_failed = _extract_notes_entities(
        parsed_files,
        grok_client,
        output_root,
        config,
        paths,
        max_parallel,
        heartbeat,
        logger,
        optional=any_optional and not skip_optional,
    )
    return processed + notes_done, failed + notes_failed


def _run_batch_rounds(
    parsed_files,
    grok_client,
    output_root,
    config,
    paths,
    max_parallel,
    logger,
    counts,
):
    """Submit the queued requests, re-run the whole pass (core + optional extractors) in batch
    mode, and repeat until a pass queues nothing. A pass that queues nothing has written
    everything from the cache, so the run is complete. Past ``batch.max_rounds`` the run stops
    with an alert + diagnostics instead of submitting more. Returns (processed, failed).
    """
    from src.utils.batch_api import BatchCollector, in_task_wait_minutes
    from src.utils.batch_rounds import (
        DEFAULT_MAX_ROUNDS,
        BatchRounds,
        BatchRoundsExceeded,
        first_round_from_env,
    )
    from src.utils.heartbeat import Heartbeat

    books = sorted({pf.parent.name for pf in parsed_files})
    base = f"phase2-{'-'.join(books)}-{len(parsed_files)}files"
    rounds = BatchRounds(
        scope=",".join(books),
        cap=int(config.get("batch", {}).get("max_rounds", DEFAULT_MAX_ROUNDS)),
        first=first_round_from_env(),
    )
    wait_minutes = in_task_wait_minutes(config)
    started = time.monotonic()
    processed, failed = counts
    while grok_client._batch_collector and len(grok_client._batch_collector) > 0:
        queued = list(grok_client._batch_collector.requests)
        if not rounds.admit(queued, grok_client):
            # alerted: no more spend
            raise BatchRoundsExceeded(rounds.cap, rounds.scope)
        logger.info(
            "[phase2] Batch round %d: submitting %d requests (waiting up to %.0f min)",
            rounds.count,
            len(queued),
            wait_minutes,
        )
        # not answered within the wait -> BatchPending: the poller resumes the book. The round
        # suffix survives truncation (a resumed task reads the round from the name).
        suffix = f"-r{rounds.count}-{len(queued)}reqs"
        batch_id = grok_client.submit_batch(
            batch_name=base[: 128 - len(suffix)] + suffix,
            max_wait_minutes=wait_minutes,
        )
        if not batch_id:  # submit_batch returns None only for an empty collector
            raise RuntimeError(
                f"batch round {rounds.count}: {len(queued)} requests queued but not submitted"
            )
        grok_client.batch_mode = (
            True  # the next round queues what this one's answers unlock
        )
        grok_client._batch_collector = BatchCollector()
        heartbeat = Heartbeat(
            timeout=300, label=f"Phase 2 (batch round {rounds.count + 1})"
        )
        heartbeat.start()
        try:
            processed, failed = _run_core_extraction(
                parsed_files,
                grok_client,
                output_root,
                config,
                paths,
                max_parallel,
                heartbeat,
                logger,
            )
        finally:
            heartbeat.stop()
    rounds.complete(time.monotonic() - started)
    retried, retry_failed = _finish_after_rounds(
        parsed_files, grok_client, logger, rounds.count
    )
    return processed + retried, failed + retry_failed


def _finish_after_rounds(parsed_files, grok_client, logger, n_rounds):
    """After the last round (or none: everything was cached): leave batch mode and retry the
    chapters whose events still failed (live; a no-op in batch mode). Returns (retried, failed).
    """
    grok_client.batch_mode = False
    grok_client._batch_collector = None
    logger.info("[phase2] Batch rounds complete after %d round(s)", n_rounds)
    return _retry_missing_events(parsed_files, grok_client, logger)


def _run_batch_rounds_or_exit(
    parsed_files,
    grok_client,
    output_root,
    config,
    paths,
    max_parallel,
    logger,
    counts,
):
    """``_run_batch_rounds``; returns (processed, failed) when the book is finished. Otherwise
    exits, with ``.phase_results.json`` saying why:

    - a round not answered within the in-task wait -> exit ``HANDED_OFF_EXIT`` (75): the poller
      retrieves the batch and a new task resumes the book (``pending_batch``);
    - over the round cap (alerted) -> exit 1: the book is incomplete (``incomplete``), nothing
      downstream (dedup gate, Phase 3) runs on it."""
    from src.utils.batch_api import BatchPending
    from src.utils.batch_rounds import HANDED_OFF_EXIT, BatchRoundsExceeded

    processed, failed = counts
    try:
        return _run_batch_rounds(
            parsed_files,
            grok_client,
            output_root,
            config,
            paths,
            max_parallel,
            logger,
            counts,
        )
    except BatchPending as e:
        logger.info("[phase2] %s: handed to the poller", e)
        _write_phase_results(
            output_root,
            processed,
            failed,
            pending_batch=e.batch_id,
            pending_batch_name=e.batch_name,
        )
        sys.exit(HANDED_OFF_EXIT)
    except BatchRoundsExceeded as e:
        logger.error("[phase2] %s", e)
        _write_phase_results(output_root, processed, failed, incomplete=str(e))
        sys.exit(1)


def _run_post_extraction_steps(
    base_dir, grok_client, paths, config, output_root, logger, processed, failed
):
    """Steps 4-5 on the FINISHED extraction output (after any batch rounds): maps, images,
    source-section enrichment (live: not batch-aware), analysis, stats."""
    _extract_external_maps(base_dir, grok_client, paths, config, logger)
    _extract_images(output_root, config, logger)
    _link_sub_events(output_root)
    _run_source_section_enrichment(output_root, grok_client, logger)
    _run_analysis(output_root, logger)
    logger.info("Phase 2 complete: %d processed, %d failed", processed, failed)
    grok_client.log_cache_stats()
    from src.utils.semantic_flags import RESOLVED_IN_PHASE3
    from src.utils.validation_stats import write_validation_stats as _write_val_stats

    # places without coordinates are geocoded in Phase 3: no defect yet
    _write_val_stats(paths["output_root"], deferred_flags=RESOLVED_IN_PHASE3)


def _link_sub_events(output_root) -> None:
    """D38: every sub-event lists the ids of every entity it mentions (derived from the records
    just written; no Grok call). Alerts inside; never stops the phase."""
    from src.extraction.sub_event_links import link_sub_events, scope_book

    try:
        link_sub_events(Path(output_root), scope_book())
    except (
        Exception
    ) as e:  # noqa: BLE001 - links are re-derived by Phase 3; never fail Phase 2
        observe_error(
            "sub_event_links",
            "step_failed",
            note="the sub-event entity links were not written this run "
            f"({type(e).__name__}); Phase 3 re-derives them - if it repeats, fix the error and "
            "re-run Phase 3 for the book",
            err=type(e).__name__,
        )


def _warn_if_env_contradicts_config(env_value: str, logger) -> None:
    """BATCH_PHASE2 (deploy-time) silently overriding config.yaml batch.phase2 is how batching was
    off for a week while config said on. Make a disagreement an actionable alert."""
    try:
        from src.utils.config import load_config

        cfg_on = bool(load_config().get("batch", {}).get("phase2", False))
    except Exception:  # noqa: BLE001 - the check is advisory; never block extraction
        return
    env_on = env_value in ("true", "1", "yes", "on")
    env_off = env_value in ("false", "0", "no", "off")
    if (env_on and not cfg_on) or (env_off and cfg_on):
        from src.utils.observe import observe_warn

        observe_warn(
            "batch",
            "mode_config_mismatch",
            note=(
                f"BATCH_PHASE2={env_value} (task env) overrides config.yaml batch.phase2="
                f"{str(cfg_on).lower()}; to make them agree redeploy with "
                f"BATCH_PHASE2={str(cfg_on).lower()} bash scripts/deploy_all.sh (or change "
                "config.yaml)"
            ),
            env=env_value,
            config=cfg_on,
        )


def _resolve_batch_mode(cli_batch: bool, logger) -> bool:
    """BATCH_PHASE2 env override of the --batch CLI flag. The phase2 task-def hardcodes --batch,
    so BATCH_PHASE2=false/0/no/off is the only way to force SYNCHRONOUS extraction without editing
    the command; true/1/yes/on forces batch. Env wins; unset leaves the CLI value."""
    bp = os.environ.get("BATCH_PHASE2")
    if bp is None:
        return cli_batch
    v = bp.strip().lower()
    _warn_if_env_contradicts_config(v, logger)
    if v in ("false", "0", "no", "off"):
        if cli_batch:
            logger.info(
                "BATCH_PHASE2=%s overrides --batch: forcing SYNCHRONOUS extraction", bp
            )
        return False
    if v in ("true", "1", "yes", "on"):
        return True
    return cli_batch


def main():
    """Main entry point for Phase 2. An unreadable stored index/registry/record (already alerted
    once per file by ``entity_records.report_corrupt``) ends the run with EXIT_DATA_CORRUPT: the
    book is held for the operator instead of retried."""
    from src.utils.stop_cause import EXIT_DATA_CORRUPT

    try:
        return _run_phase2()
    except RecordCorrupt:
        return EXIT_DATA_CORRUPT


def _run_phase2():
    """Main entry point for Phase 2."""
    parser = argparse.ArgumentParser(
        description="Extract events from parsed WWII documents"
    )
    parser.add_argument(
        "--log-level",
        choices=["TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL"],
        default=None,
        help="Set logging level (overrides config.yaml)",
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Use xAI Batch API (50%% cost reduction, async processing)",
    )
    parser.add_argument(
        "--book",
        default=None,
        help="Scope extraction to a single book (output book dir name). Without "
        "it, ALL parsed chapters in the corpus are processed.",
    )
    parser.add_argument(
        "--expected-count",
        type=int,
        default=None,
        help="Expected number of chapters to process. If the actual number of "
        "parsed files to be processed differs, ABORT (fail-loud scope guard "
        "against an unintended whole-corpus run).",
    )
    args = parser.parse_args()

    # Load configuration
    base_dir = Path(__file__).parent
    config = load_config(base_dir / "config.yaml")
    paths = get_paths(config, base_dir)

    from src.utils.validation_stats import reset_stats as _reset_val_stats

    _reset_val_stats()

    # Setup logging
    log_config = config.get("logging", {})
    log_level = args.log_level or log_config.get("level", "INFO")
    logger = setup_logging(
        level=log_level,
        log_file=log_config.get("file"),
        console=log_config.get("console", True),
    )

    logger.info("Starting Phase 2: Event and Entity Extraction")

    # BATCH_PHASE2 env override of the --batch CLI flag (the phase2 task-def hardcodes --batch;
    # this env is the only way to force SYNCHRONOUS extraction without editing the command).
    args.batch = _resolve_batch_mode(args.batch, logger)

    # Step 0: Complete metadata
    logger.info("[phase2 step 0/5] Checking metadata completeness")
    _complete_metadata(base_dir, paths, logger, batch_mode=args.batch)

    # Check for API key
    from dotenv import load_dotenv

    load_dotenv()

    if not os.getenv("GROK_API_KEY"):
        logger.error("GROK_API_KEY not found in environment")
        logger.error("Please create .env file with your API key")
        sys.exit(1)

    # Initialize Grok client
    cache_dir = paths["api_cache"]
    cache_dir.mkdir(parents=True, exist_ok=True)
    grok_client = GrokClient(cache_dir, batch_mode=args.batch)
    if args.batch:
        logger.info(
            "Batch mode enabled — collecting requests for xAI Batch API (50%% off)"
        )
    logger.info("Initialized Grok client with API cache: %s", cache_dir)

    # Ensure cache directories exist
    for cache_type in ["image_cache", "map_cache"]:
        if cache_type in paths:
            paths[cache_type].mkdir(parents=True, exist_ok=True)

    # Find parsed files
    output_root = paths["output_root"]
    from src.utils.config import get_content_root

    content_root = get_content_root(paths)
    parsed_files = list(content_root.rglob("*-parsed.json"))

    if not parsed_files:
        logger.error("No parsed files found in %s", content_root)
        logger.error("Please run phase1_parse.py first")
        sys.exit(1)

    # Scope + fail-loud guard: a scoped intent must not silently become a
    # whole-corpus run. --book takes precedence; otherwise fall back to the
    # BOOK_NAME env the ECS entrypoint sets for the triggering title, so the
    # extraction scope matches what was downloaded.
    scope_book = args.book or os.environ.get("BOOK_NAME", "").strip() or None
    parsed_files = _apply_scope_guard(
        parsed_files, scope_book, args.expected_count, content_root, logger
    )
    parsed_files = _apply_chapter_scope(
        parsed_files, os.environ.get("PHASE2_CHAPTERS", ""), logger
    )

    logger.info("Found %d parsed file(s)", len(parsed_files))

    # Start heartbeat monitor (warns if no progress for 5 minutes)
    from src.utils.heartbeat import Heartbeat

    heartbeat = Heartbeat(timeout=300, label="Phase 2")
    heartbeat.start()
    heartbeat.ping("Step 1: parallel extraction started")

    # -----------------------------------------------------------------------
    # Steps 1-3: Parallel extraction, retry, optional entities
    # -----------------------------------------------------------------------
    logger.info(
        "[phase2 step 1/5] Extracting events and entities (%d chapters)",
        len(parsed_files),
    )

    from src.extraction.batch_parallel import process_chapters_parallel

    max_parallel = config.get("concurrency", {}).get("max_parallel_chapters", 3)

    heartbeat.ping("Step 1: parallel extraction started")

    processed, failed = _run_core_extraction(
        parsed_files,
        grok_client,
        output_root,
        config,
        paths,
        max_parallel,
        heartbeat,
        logger,
    )

    logger.info(
        "[phase2 step 1/5] Core extraction complete: %d processed, %d failed",
        processed,
        failed,
    )

    heartbeat.stop()

    # Batch mode: ROUNDS of collect -> submit -> re-run until a pass queues nothing (each
    # dependent stage - events, entities, equipment refine / identity / re-check ... - is one
    # round), with a round cap + alert + diagnostics (src/utils/batch_rounds.py). Steps 4-5 run
    # AFTER the rounds, on the finished output (before, they saw the first collect pass only).
    if args.batch:
        processed, failed = _run_batch_rounds_or_exit(
            parsed_files,
            grok_client,
            output_root,
            config,
            paths,
            max_parallel,
            logger,
            (processed, failed),
        )

    _run_post_extraction_steps(
        base_dir, grok_client, paths, config, output_root, logger, processed, failed
    )

    from src.utils.http_pool import close_session

    close_session()

    # Post-Phase-2 data validation (docs/current/PHASE2_DATA_VALIDATION.md). Runs on the FULLY
    # FINALIZED corpus (after any --batch re-run). Fail-safe: logs the LOUD result + surfaces
    # failures but never aborts the phase here (the standalone CLI / CI can hard-gate on exit code).
    try:
        from scripts.validate_phase2 import run as _validate_phase2

        rc = _validate_phase2(str(output_root), strict_enrichment=False)
        logger.info("Post-Phase-2 validation exit=%d (0=pass, 1=fail)", rc)
    except Exception as e:  # noqa: BLE001 - validation must not crash the phase
        logger.warning("Post-Phase-2 validation skipped: %s", e)

    # Write results for entrypoint notification
    _write_phase_results(output_root, processed, failed)


def _write_phase_results(
    output_root,
    processed,
    failed,
    incomplete="",
    pending_batch="",
    pending_batch_name="",
):
    """Write phase results JSON for entrypoint to read. ``incomplete`` - why the run stopped
    before finishing (the book must not be treated as done); ``pending_batch`` - the batch handed
    to the poller (the book resumes when it is retrieved)."""
    logger = logging.getLogger(__name__)
    results_file = output_root / ".phase_results.json"
    entity_counts = {}
    for subdir in [
        "people",
        "people_groups",
        "places",
        "dates",
        "equipment",
        "weather",
        "logistics",
        "casualties",
        "maps",
        "supplemental",
    ]:
        d = output_root / subdir
        if d.exists():
            entity_counts[subdir] = len(
                [f for f in d.glob("*.json") if f.name != "index.json"]
            )
    results_file.write_text(
        json.dumps(
            {
                "processed": processed,
                "failed": failed,
                "entity_counts": entity_counts,
                **({"incomplete": incomplete} if incomplete else {}),
                **({"pending_batch": pending_batch} if pending_batch else {}),
                **(
                    {"pending_batch_name": pending_batch_name}
                    if pending_batch_name
                    else {}
                ),
            }
        ),
        encoding="utf-8",
    )
    if incomplete or pending_batch:
        return  # the run stopped before finishing: no end-of-phase verdicts on partial output

    # Sanity check: warn if all optional extractors produced 0 with >5 events
    optional_types = ["equipment", "weather", "logistics", "casualties"]
    event_count = entity_counts.get("dates", 0)  # dates ~= event count proxy
    content_dir = output_root / "content"
    if content_dir.exists():
        event_count = len(list(content_dir.rglob("*-event.json")))
    if event_count > 5:
        all_zero = all(entity_counts.get(t, 0) == 0 for t in optional_types)
        if all_zero:
            logger.warning(
                "⚠ All optional extractors produced 0 entities with %d events — possible extraction failure",
                event_count,
            )

    # End-of-run per-entity-type persisted-count summary (OBSERV phase2.summary + a LOUD
    # phase2.summary.zero for any type at 0). Emitted HERE because this is the single final point
    # reached by ALL modes (incl. the batch retrieve re-run), so counts reflect the final corpus.
    _phase2_counts = _log_phase2_summary(output_root, logger)
    from src.utils.wikimedia_client import summarize as _wikimedia_summary

    _wikimedia_summary("phase2")

    # End-of-phase referential enforcement — AFTER all extraction.
    #   • ECS/S3 run (S3_BUCKET set): NOT here. It reads S3, but this process's output is uploaded
    #     only AFTER it exits (ecs_entrypoint._final_sync), so it would audit a partially-synced
    #     corpus -> false danglers (observed: images.SourceSectionID 14/14 for source_section files
    #     written seconds before). ecs_entrypoint runs it post-sync on EVERY exit (success or fail).
    #   • Local run (no S3_BUCKET): the local tree is authoritative -> run it here.
    if not os.environ.get("S3_BUCKET"):
        _local_referential_enforce(output_root, logger)

    # Provenance completeness audits the LOCAL tree (this run's records) — no sync race, so it
    # always runs here, BEFORE the yield gate below can halt the phase.
    try:
        from src.utils.provenance_integrity import run_for_phase as _prov_enforce

        _prov_enforce(output_root, phase="Phase 2")
    except Exception as _e:  # noqa: BLE001 - enforcement must never crash a phase
        logger.warning("provenance-completeness enforcement skipped: %s", _e)

    # Data-quality gate: compare extracted yield to the DETERMINISTIC floor from the source text.
    # A book-jeopardizing shortfall (the paragraph_numbers fingerprint) HALTS the job for
    # root-cause rather than persisting a corrupt corpus + chaining to Phase 3 (owner directive).
    try:
        from src.utils.yield_baseline import run_quality_gate

        _verdict, _offenders = run_quality_gate(output_root, _phase2_counts or {})
        if _verdict == "fail_stop":
            raise SystemExit(3)
    except SystemExit:
        raise  # intentional halt — propagate to the orchestrator
    except (
        Exception
    ) as _e:  # noqa: BLE001 - the gate's own failure must never block a run
        logger.warning("yield quality gate skipped: %s", _e)


if __name__ == "__main__":
    import sys as _sys

    from src.utils.stop_cause import run_main

    # a Grok outage or no credits stops the run with its own exit code (task 1.2e)
    _sys.exit(run_main(main))
