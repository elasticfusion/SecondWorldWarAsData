#!/usr/bin/env python3
"""
Enrich extracted data from external sources.

Runs enrichment for various entity types (people, places, etc.)
by searching external sources and merging additional data.
"""

import argparse
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional, Tuple

from src.extraction.enrich_groups import enrich_all_groups
from src.extraction.enrich_places import enrich_all_places
from src.extraction.places import link_parent_place_ids
from src.extraction.supplemental_advanced import enrich_bibliography
from src.grok_client import BatchModeCollecting, GrokClient, book_scope
from src.schemas.entity_registry import PHASE3_COUNTED_ENTITY_DIRS
from src.utils.batch_pending import Pending
from src.utils.config import load_config
from src.utils.logger import setup_logging
from src.utils.observe import (
    observe,
    observe_anomaly,
    observe_error,
    observe_info,
    observe_warn,
    observe_warn_counted,
)
from src.utils.text_utils import collapse_text

logger = logging.getLogger(__name__)

# Strip C0 controls (\n, \r, etc.) from exception text before it enters a log line or the
# operator-facing source_stats error — prevents OBSERV log-line forging (repo convention).


def _update_lock_status(status: str) -> None:
    """Update the Phase 3 lock with current enrichment status (best-effort)."""
    if not os.environ.get("ECS_CONTAINER_METADATA_URI"):
        return  # Local mode — no lock
    from src.utils.aws_clients import get_dynamo_table
    from src.utils.phase_lock import PHASE3_SUFFIX, lock_key
    from src.utils.record_lock import condition_failed

    key = lock_key(PHASE3_SUFFIX, os.environ.get("BOOK_NAME", ""))
    try:
        # only the lock that exists: an update_item would otherwise CREATE a lock row (with no
        # ttl) that nobody holds, blocking every later Phase 3 launch
        get_dynamo_table().update_item(
            Key={"cache_key": key},
            UpdateExpression="SET #s = :s",
            ConditionExpression="attribute_exists(cache_key)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": status},
        )
    except Exception as e:  # noqa: BLE001 - best-effort status, but DON'T go silent
        if condition_failed(e):
            logger.info(
                "Phase 3 lock %s is not held: status '%s' not recorded", key, status
            )
            return
        observe(
            "phase3",
            "lock_status_failed",
            status="warn",
            err=type(e).__name__,
            note="the lock row shows a stale step; check DynamoDB access",
        )


# NOTE: people Grokipedia/Wikipedia enrichment MOVED TO PHASE 2 (people.py
# _enrich_person_phase2 -> enrich_biographies.enrich_person_from_sources). The former
# Phase-3 enrich_people_data() has been removed. Phase-3 people enrichment is OpenSERP-only
# (see the openserp_people step in main()). enrich_all_people remains in enrich_biographies
# for the module CLI + integration tests, but is intentionally NOT wired into this pipeline.


def enrich_groups_data(
    groups_dir: Path,
    grok_client: GrokClient,
    max_items: Optional[int] = None,
    max_workers: int = 6,
) -> int:
    """Enrich people groups with external data."""
    logger.info("[phase3 step 1/6] Enriching people groups")
    _update_lock_status("step 1/6: enriching people_groups")

    enriched = enrich_all_groups(
        groups_dir, grok_client, max_groups=max_items, max_workers=max_workers
    )
    logger.info(f"✓ Enriched {enriched} groups")
    return enriched


def _parse_phase3_args() -> argparse.Namespace:
    """Parse Phase 3 CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Enrich extracted data from external sources"
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("output"),
        help="Output directory containing entity subdirectories (default: output)",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path("cache/grok_cache"),
        help="Cache directory for Grok API (default: cache/grok_cache)",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        help="Maximum items per entity type to enrich (default: all)",
    )
    parser.add_argument(
        "--no-references",
        action="store_true",
        help="Don't follow references (faster, less complete)",
    )
    parser.add_argument(
        "--people-only",
        action="store_true",
        help="Only enrich people (skip other entity types)",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Set logging level (default: INFO)",
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Use xAI Batch API (50%% cost reduction, async processing)",
    )
    return parser.parse_args()


def _enrich_places_and_geocode(
    args, grok_client, max_workers, run_step, source_stats
) -> int:
    """Enrich places (hierarchy/names) then geocode coordinates (Nominatim -> hill ->
    Grok cascade). Geocoding is wrapped so it never aborts Phase 3. Returns enriched."""
    places_dir = args.output_dir / "places"
    enriched = run_step(
        "places",
        lambda: enrich_all_places(
            places_dir, grok_client, max_places=args.max_items, max_workers=max_workers
        ),
    )
    # Link parent_place_id after enrichment populates hierarchy. Wrapped in run_step (like the
    # batch-rerun path) so a raise here can't abort the rest of Phase 3 — it is surfaced + counted.
    run_step("link_parent_places", lambda: link_parent_place_ids(places_dir) or 0)

    logger.info("[phase3 step 3/6] Geocoding places (coordinates)")
    _update_lock_status("step 3/6: geocoding places")
    geocoded = _geocode_places(args, grok_client, source_stats, "geocode")
    _after_step(
        run_step, "geocode", geocoded
    )  # not run through run_step: its own stats
    return enriched + geocoded


def _after_step(run_step, name: str, count: int) -> None:
    """A step that does not go through ``run_step`` (geocoding keeps its own stats) still hands
    its queued requests to the step batches (``StepBatches.after_step``)."""
    after = getattr(run_step, "after_step", None)
    if after is not None:
        after(name, count)


def _geocode_late_places(args, grok_client, source_stats) -> int:
    """Geocode the places created after step 3 (image_place_link creates them), not on the next
    run. Only places never attempted are sent, so it costs nothing when none were created. Skipped
    when step 3 had errors or is waiting on a batch: an errored place has no status, so this pass
    would only retry it (twice the geocoder and Grok calls in an outage); the next run does.
    """
    first = source_stats.get("geocode") or {}
    if first.get("status") != "ok" or first.get("errors"):
        observe(
            "geocode",
            "late_pass_skipped",
            status="ok",
            step3_status=first.get("status"),
            step3_errors=first.get("errors", 0),
            note="places created after step 3 are geocoded on the next run",
        )
        return 0
    logger.info("[phase3] Geocoding places created after step 3")
    _update_lock_status("geocoding places created after step 3")
    return _geocode_places(args, grok_client, source_stats, "geocode_new_places")


def _geocode_places(args, grok_client, source_stats, stat: str) -> int:
    """Geocode the places not yet attempted (Nominatim -> hill -> Grok cascade), stats under
    ``source_stats[stat]``. Wrapped so it never aborts Phase 3. Returns the count geocoded. A
    place already geocoded or attempted is skipped (``_already_attempted``), so a later pass
    costs only the places created since (TODO Group 6: places created after step 2)."""
    places_dir = args.output_dir / "places"
    try:
        from src.enrichment.hill_geocode import make_hill_geocoder
        from src.enrichment.nominatim_geocode import make_nominatim_geocoder
        from src.enrichment.places_grok_geocode import (
            cascade_geocoder,
            configure_elevation,
            geocode_place,
            geocode_places_dir,
        )

        geo_cache = args.cache_dir / "geocode"
        # T2-B (opt-in, default OFF): capture places.elevation_m from the DEM at resolved coords.
        _cfg = load_config()
        _places_cfg = _cfg.get("places", {}) if isinstance(_cfg, dict) else {}
        configure_elevation(
            bool(_places_cfg.get("capture_elevation", False)), geo_cache / "elevation"
        )
        cascade = cascade_geocoder(
            make_nominatim_geocoder(geo_cache / "nominatim"),
            make_hill_geocoder(geo_cache / "elevation"),
            geocode_place,  # Grok fallback for misses
        )
        geo_report = geocode_places_dir(
            places_dir,
            grok_client,
            write=True,
            limit=args.max_items or None,
            geocoder=cascade,
        )
        logger.info(
            "Geocoding: attempted %d, geocoded %d, not-found %d, low-conf %d, errors %d",
            geo_report.attempted,
            geo_report.geocoded,
            geo_report.not_found,
            geo_report.low_confidence,
            geo_report.errors,
        )
        # Q2 coverage observability: canonical machine-parseable rollup + anomalies (geocoder
        # service down = 0-of-N; a high error rate signals a degraded cascade).
        observe(
            "geocode",
            "summary",
            status="ok",
            pass_=stat,
            attempted=geo_report.attempted,
            geocoded=geo_report.geocoded,
            not_found=geo_report.not_found,
            low_conf=geo_report.low_confidence,
            errors=geo_report.errors,
        )
        if geo_report.attempted > 0 and geo_report.geocoded == 0:
            observe_anomaly(
                "geocode",
                "zero_geocoded",
                attempted=geo_report.attempted,
                geocoded=0,
                note="every place failed to geocode; the geocoder cascade is likely unreachable. "
                "Check the geocoder logs, then re-run phase 3 (the places stay un-geocoded)",
            )
        elif geo_report.errors and geo_report.errors >= max(
            1, geo_report.attempted // 2
        ):
            observe_anomaly(
                "geocode",
                "high_error_rate",
                errors=geo_report.errors,
                attempted=geo_report.attempted,
                note="at least half the geocoding attempts errored; check the geocoder logs, "
                "then re-run phase 3 (errored places are retried)",
            )
        source_stats[stat] = {
            "enriched": _stat_enriched(source_stats, stat) + geo_report.geocoded,
            # per-place errors are RECORD failures: those places stay un-geocoded and are
            # retried next run, so they do not fail the step (only a raise does, owner
            # 2026-11-18); the count is shown in the completion summary
            "status": "ok",
            "attempted": geo_report.attempted,
            "not_found": geo_report.not_found,
            "low_confidence": geo_report.low_confidence,
            "errors": geo_report.errors,
        }
        return geo_report.geocoded
    except BatchModeCollecting as e:
        # places were queued for the batch: the step is pending; what WAS geocoded counts
        done = _stat_enriched(source_stats, stat) + getattr(e, "geocoded", 0)
        source_stats[stat] = {"enriched": done, "status": "pending"}
        return getattr(e, "geocoded", 0)
    except Exception as e:  # noqa: BLE001 - geocoding must not abort Phase 3
        logger.error(
            "Geocoding step FAILED (places left un-geocoded): %s", e, exc_info=True
        )
        source_stats[stat] = _raised_step_stats(e)
        return 0


def _run_document_media_steps(args, config, grok_client, run_step) -> int:
    """Maps + images that are IN the source document. Deliberately NOT inside the OpenSERP group
    and NOT gated by external_maps.enabled / use_openserp: those flags control the paid web search;
    gating document media with them silently dropped every in-doc map (and would skip the
    deferred map vision). Returns the count produced."""
    out = args.output_dir
    ext_config = config.get("external_maps", {})
    produced = 0
    # M1: IN-DOCUMENT map links (author-curated maps linked from the narrative, e.g.
    # [Map VIII](maps/*.jpg)) -> Map entities ALWAYS (Phase 2 skips these as images, so not
    # persisting them would lose them); the paid vision read of what each shows (stored on the Map
    # record) stays behind external_maps.recycle_in_doc_maps. Fail-safe.
    produced += run_step(
        "in_doc_map_links",
        lambda: _ingest_in_doc_map_links(out, grok_client, ext_config),
    )
    # Deferred map-vs-image vision: Phase 2 marks non-ibiblio (ambiguous) images pending_vision;
    # they MUST be decided here (maps become Map entities). Never skipped; leftovers alert.
    produced += run_step(
        "image_map_vision",
        lambda: _resolve_pending_image_map_vision(out, grok_client, config),
    )
    # The place and the date of the action each document image illustrates, from its caption,
    # a date written in it (read by the vision step above), the nearest dated paragraph, then
    # its sub-event / event range (owner 2026-12-16). Deterministic: no Grok.
    produced += run_step("image_date_place", lambda: _link_image_dates_places(out))
    # D23: what is DRAWN on each relevant, legible map (places, units, lines, areas) as GeoJSON,
    # linked to places / people_groups / dates. One read per map, never repeated.
    produced += run_step(
        "map_features", lambda: _read_map_features(out, grok_client, config)
    )
    # Then what the first reads left behind (owner 2026-12-16): where each map is cited (chapter,
    # sub-event, page), a unit label read as map notation (folded into the unit it names, with the
    # commander linked to his person record). Deterministic, idempotent: no Grok.
    produced += run_step(
        "map_feature_repairs", lambda: _repair_map_features(out, config)
    )
    return produced


# D22: this process's OpenSERP fill decision (phase3_enqueue_openserp.decide). Made once per run:
# the batch rounds of one run repeat the pass and must not fill the queue again.
_OPENSERP_FILL: dict = {}


def _fill_book() -> str:
    """The book this run fills for ("all" for an unscoped run, as the batch rounds name it)."""
    return os.environ.get("BOOK_NAME") or "all"


def _openserp_fill_decision(args, config) -> str:
    """WAIT while the SQS workers search this book (the OpenSERP entity steps are skipped and
    the run hands off), else RUN. Only a batch run hands its searches to the workers."""
    from phase3_enqueue_openserp import RUN, decide

    if "decision" not in _OPENSERP_FILL:
        decision = RUN
        if getattr(args, "batch", False):
            book = _fill_book()
            run = os.environ.get("ECS_TASK_ID") or f"local-{os.getpid()}"
            try:
                decision = decide(args.output_dir, book, run, config, args.max_items)
            except Exception as e:  # noqa: BLE001 - the steps search by themselves
                observe(
                    "phase3",
                    "openserp_fill_unavailable",
                    status="warn",
                    err=type(e).__name__,
                    note=(
                        "Phase 3 sends its OpenSERP searches itself (slower). Check "
                        "the task's DynamoDB/SQS access"
                    ),
                )
        _OPENSERP_FILL["decision"] = decision
    return _OPENSERP_FILL["decision"]


def _openserp_waits_for_workers() -> bool:
    from phase3_enqueue_openserp import WAIT

    return _OPENSERP_FILL.get("decision") == WAIT


def _close_openserp_fill(config) -> None:
    """The run finished on a drained (or taken-over stale) fill: it is used up (the next run fills
    again). Any other run leaves the fill alone."""
    from phase3_enqueue_openserp import USED, close

    if _OPENSERP_FILL.get("decision") == USED:
        close(_fill_book(), config)


def _hand_off_to_workers(args, config, enriched: int, source_stats: dict):
    """At the end of a run's rounds: ``HANDED_OFF_EXIT`` with ``pending_drain`` in the results
    while the SQS workers search this book (the autoscaler launches it again when the queue is
    empty, and that run's OpenSERP steps read the answers from the cache); else None, and the
    book's used fill is closed."""
    if not _openserp_waits_for_workers():
        _close_openserp_fill(config)
        return None
    from src.utils.batch_rounds import HANDED_OFF_EXIT

    observe(
        "phase3",
        "handed_to_openserp_workers",
        status="ok",
        book=_fill_book(),
        errored=(",".join(_sources_with(source_stats, "error")) or "-"),
        pending=(",".join(_sources_with(source_stats, "pending")) or "-"),
        note=(
            "the run resumes when the workers have searched; these steps run again "
            "then"
        ),
    )
    _results_note(args, enriched, source_stats, pending_drain=_fill_book())
    return HANDED_OFF_EXIT


def _run_openserp_entity_steps(args, grok_client, run_step, openserp_url) -> int:
    from src.enrichment.openserp_enrichment import (
        enrich_equipment_with_openserp,
        enrich_groups_with_openserp,
        enrich_people_with_openserp,
        enrich_places_with_openserp,
        enrich_source_sections_with_openserp,
    )

    out = args.output_dir
    enriched = run_step(
        "openserp_people",
        lambda: enrich_people_with_openserp(
            out / "people", openserp_url, grok_client, args.max_items
        ),
    )
    enriched += run_step(
        "openserp_equipment",
        lambda: enrich_equipment_with_openserp(
            out / "equipment", openserp_url, grok_client, args.max_items
        ),
    )
    enriched += run_step(
        "openserp_groups",
        lambda: enrich_groups_with_openserp(
            out / "people_groups", openserp_url, grok_client, args.max_items
        ),
    )
    enriched += run_step(
        "openserp_places",
        lambda: enrich_places_with_openserp(
            out / "places", openserp_url, grok_client, args.max_items
        ),
    )
    enriched += run_step(
        "openserp_source_sections",
        lambda: enrich_source_sections_with_openserp(
            out, openserp_url, grok_client, args.max_items
        ),
    )
    return enriched


def _run_openserp_map_steps(args, config, grok_client, run_step, openserp_url) -> int:
    """External maps via live web search - MOVED FROM PHASE 2 so OpenSERP/NAT come up exactly
    once (here). Imports map images for places via OpenSERP; the LOCAL external_maps.yaml corpus
    import stays in Phase 2."""
    ext_config = config.get("external_maps", {})
    if not ext_config.get("enabled", False):
        return 0
    from src.extraction import map_finds
    from src.extraction.openserp_maps import import_openserp_maps

    out = args.output_dir
    # D17: the map finds a person approved become map records (before new ones are searched)
    enriched = run_step(
        "approved_external_maps",
        lambda: map_finds.apply_approved(out / "external_maps", ext_config),
    )
    enriched += run_step(
        "openserp_external_maps",
        lambda: import_openserp_maps(
            places_dir=out / "places",
            output_dir=out / "external_maps",
            grok_client=grok_client,
            max_places=ext_config.get("max_places") or args.max_items,
            search_limit=ext_config.get("search_limit", 50),
            openserp_url=openserp_url,
            page_timeout=ext_config.get("page_download_timeout", 10),
            image_timeout=ext_config.get("image_download_timeout", 30),
            image_storage_path=ext_config.get("image_storage_path"),
            trusted_hosts=map_finds.trusted_hosts(ext_config),
        ),
    )
    return enriched


def _run_openserp_enrichment(args, config, grok_client, run_step) -> int:
    """Run the OpenSERP enrichment step-group (people/equipment/groups/places/
    source-sections + optional external maps + metrics): web search only. Returns total
    enriched. While the SQS workers search this book (D22) the entity steps wait for them.
    """
    logger.info("[phase3 step 5/6] OpenSERP enrichment (people + equipment)")
    _update_lock_status("step 5/6: enriching openserp")
    try:
        from src.enrichment.openserp_enrichment import (
            reset_metrics as _reset_openserp_metrics,
        )
        from src.enrichment.openserp_enrichment import (
            write_metrics as _write_openserp_metrics,
        )

        _reset_openserp_metrics()
    except (
        Exception
    ) as e:  # noqa: BLE001 - a scaffolding failure must not abort the phase
        observe_warn(
            "phase3",
            "openserp_skipped",
            reason=type(e).__name__,
            note="import/reset failed, OpenSERP enrichment group skipped; fix the import error",
        )
        return 0
    openserp_url = config.get("external_maps", {}).get(
        "openserp_url", "http://localhost:7001"
    )
    decision = _openserp_fill_decision(args, config)
    from phase3_enqueue_openserp import USED
    from src.enrichment import openserp_enrichment as _oe

    # a used fill: what the cache lacks was topped up through the workers; never searched from
    # the NAT here (its one IP gets blocked; owner 2026-12-15)
    _oe.block_live_search(decision == USED)
    if _openserp_waits_for_workers():
        # the whole group runs in the resumed run (the map steps too: one OpenSERP pass); the
        # metrics are written by the run that searches
        logger.info("[phase3] OpenSERP steps wait for the SQS workers")
        return 0
    try:
        enriched = _run_openserp_entity_steps(args, grok_client, run_step, openserp_url)
        enriched += _run_openserp_map_steps(
            args, config, grok_client, run_step, openserp_url
        )
    finally:
        _say_skipped_live_searches()
        _oe.block_live_search(False)  # later steps / passes decide again
        # Durable OpenSERP effectiveness/health metrics -> output/metrics/openserp_metrics.json,
        # also when a step's batch round stops the run mid-group (the resumed run resets them)
        try:
            _write_openserp_metrics(args.output_dir)
        except Exception as e:  # noqa: BLE001 - metrics write must not abort the phase
            observe(
                "phase3",
                "openserp_metrics_write_failed",
                status="warn",
                reason=type(e).__name__,
            )
    return enriched


def _say_skipped_live_searches() -> None:
    """The searches a used fill's cache lacked and this run did not send from the NAT."""
    from src.enrichment import openserp_enrichment as _oe

    skipped = _oe.skipped_live_searches()
    if skipped:
        observe_warn(
            "phase3",
            "openserp_live_searches_skipped",
            skipped=skipped,
            book=_fill_book(),
            note="the worker fill was topped up its maximum times and the cache still lacks "
            "these searches (each answer the engines degraded is never cached); their "
            "entities stay unsearched and the book's next fill asks them again. Many: check "
            "the worker service's log (/ecs/<env>-wwii-openserp-worker) for blocked engines",
        )


def _run_document_link_steps(args, config, grok_client, run_step) -> int:
    """Steps that work on the book's own documents and records, NOT web search: they run whether
    or not OpenSERP is on or reachable (task 1.4; they used to sit inside the OpenSERP group, so
    `use_openserp: false` or a failed OpenSERP import silently skipped them and the
    SourceSectionID stamp). Each keeps its own config gate. Returns the count produced.
    """
    out = args.output_dir
    enriched = 0
    # M3: link document photos to the PersonIDs they depict (caption-driven). Independent of the
    # maps feature; runs after people are written. Gated by images.link_people (default on).
    if config.get("images", {}).get("link_people", True):
        enriched += run_step(
            "image_person_link",
            lambda: _link_images_to_people(out, grok_client),
        )
    # M4: follow ALL links in parsed docs -> recognize media type -> relevancy-gate -> enqueue for
    # HUMAN review (no auto-ingestion). Gated by links.review_external (default on).
    if config.get("links", {}).get("review_external", True):
        enriched += run_step(
            "link_asset_review",
            lambda: _review_external_links(out, grok_client),
        )
    # M5: classify terrain/aerial document photos -> link them to the PlaceID they depict (creating
    # the place if described-but-new). Gated by images.link_places (default on).
    if config.get("images", {}).get("link_places", True):
        enriched += run_step(
            "image_place_link",
            lambda: _link_images_to_places(out, grok_client),
        )
    # M8: index the links to OTHER ibiblio volumes (ULID-attributed citations + the list of cited
    # volumes to ingest; nothing fetched or uploaded). Gated by links.intra_corpus (default on).
    if config.get("links", {}).get("intra_corpus", True):
        enriched += run_step(
            "intra_corpus_links",
            lambda: _process_intra_corpus_links(out),
        )
    # Provenance: stamp a resolvable SourceSectionID onto every content event (+ sub-events) from
    # the committed source_section records, so entity -> event -> SECTION is a hard enforceable ID
    # chain (not filename-convention only). Always runs; fail-safe.
    enriched += run_step(
        "event_provenance_stamp",
        lambda: _stamp_event_provenance(out),
    )
    return enriched


def _award_lists(out) -> int:
    """Awards from the book's award lists (src/extraction/award_lists), each new one's citation
    looked up (enrich_biographies._source_award_citations). Returns 0: the step's OBSERV line
    counts the people changed."""
    from src.extraction.award_lists import run
    from src.extraction.enrich_biographies import (
        _award_citations_enabled,
        _source_award_citations,
    )

    # the citation lookup only when it is switched on (enrichment.award_citations)
    run(out, cite=_source_award_citations if _award_citations_enabled() else None)
    return 0


def _label_sources(out) -> int:
    """D8/D9 sourcing labels on the bibliography records (src/extraction/source_label_step).
    Returns 0: labelling is not enrichment (its OBSERV line counts what changed)."""
    from src.extraction.source_label_step import label_bibliography
    from src.extraction.sub_event_links import scope_book

    label_bibliography(out, scope_book())
    return 0


def _link_sub_events(out) -> int:
    """D38 sub-event entity links (src/extraction/sub_event_links). Returns 0: re-linking is not
    enrichment (the step's own OBSERV line counts the event files changed)."""
    from src.extraction.sub_event_links import link_sub_events, scope_book

    link_sub_events(out, scope_book())
    return 0


def _stamp_event_provenance(out) -> int:
    """Stamp SourceSectionID onto content events from source_section records. Fail-safe -> 0."""
    from src.extraction.event_provenance import stamp_event_source_sections

    return stamp_event_source_sections(out)


def _load_parsed_docs(out, unreadable_books=None) -> list:
    """Load all parsed.json docs under out/content (shared by the M1 map-link + M3 image-person
    steps). ``unreadable_books``: a set that receives the book (``content/<book>/``) of each parsed
    file that could not be read. Fail-safe: returns [] on any error."""
    import logging

    log = logging.getLogger(__name__)
    docs = []
    unreadable = 0
    try:
        from src.utils.entity_records import load_record

        for pf in (out / "content").rglob("*-parsed.json"):
            # a corrupt parsed doc is alerted and holds the book (entity_records.load_record)
            doc = load_record(pf, "parsed_docs")
            if isinstance(doc, dict):
                # the parsed file's chapter key and book folder, as Phase 2 names bibliography
                # mentions by them (phase2_extract: pf.name / pf.parent.name)
                doc["_parsed_chapter"] = pf.name[: -len("-parsed.json")]
                doc["_parsed_book"] = pf.parent.name
            if doc is None:
                unreadable += 1
                if unreadable_books is not None:
                    rel = pf.relative_to(out / "content").parts
                    unreadable_books.add(rel[0] if len(rel) > 1 else "")
            else:
                docs.append(doc)
    except Exception as exc:  # noqa: BLE001
        observe_error(
            "phase3",
            "parsed_docs_scan_failed",
            err=type(exc).__name__,
            note="the parsed-docs scan raised, so the map-link and image-person steps run on no "
            "documents; fix the error named in err and re-run phase 3",
        )
        return []
    if unreadable:
        observe(
            "phase3",
            "parsed_docs_load",
            status="warn",
            loaded=len(docs),
            unreadable=unreadable,
        )
    if not docs:
        _warn_no_parsed_docs(out)
    return docs


def _warn_no_parsed_docs(out) -> None:
    """No parsed documents are available: every step that reads the source document (in-document
    maps, image->person links, link review, ...) will silently produce nothing. Alert once.
    """
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "phase3",
        "no_parsed_docs",
        key=("no_parsed_docs",),
        every=10**9,
        note=(
            f"no *-parsed.json under {out}/content, so in-document maps, image-person links and "
            "link review are SKIPPED; Phase 3 must download output/content/ (it does for book-"
            "scoped and unscoped runs) - check the S3 sync in this task's log and re-run Phase 3"
        ),
        out=str(out),
    )


def _link_images_to_people(out, grok_client) -> int:
    """M3: resolve captioned document photos to PersonIDs and link them into people.images[].
    Returns the count linked. Fail-safe."""
    from src.extraction.image_person_link import link_images_to_people

    docs = _load_parsed_docs(out)
    if not docs:
        return 0
    summary = link_images_to_people(docs, out / "people", grok_client=grok_client)
    observe(
        "phase3",
        "step",
        status="ok",
        name="image_person_link",
        images=summary.get("images", 0),
        linked=summary.get("linked", 0),
        skipped=summary.get("skipped", 0),
    )
    return int(summary.get("linked", 0))


def _doc_link_content(doc) -> str:
    """Assemble link-bearing text for one parsed doc: paragraph bodies (inline links intact) plus
    already-parsed footnotes rendered as markdown links so their targets are extracted too.
    """
    parts = [
        p.get("text", "") for p in (doc.get("paragraphs") or []) if isinstance(p, dict)
    ]
    for fn in doc.get("footnotes") or []:
        if isinstance(fn, dict) and fn.get("url"):
            parts.append(f"[{fn.get('text', '') or fn.get('number', '')}]({fn['url']})")
    return "\n".join(parts)


def _review_external_links(out, grok_client) -> int:
    """M4: extract + recognize + relevancy-gate every link in the parsed docs and enqueue the kept
    ones for human review (carrying the originating SourceSectionID ULID). Returns the count
    enqueued. Fail-safe."""
    from src.extraction.link_assets import enqueue_doc_links

    docs = _load_parsed_docs(out)
    if not docs:
        return 0
    book_to_section = _book_section_index(out)  # CRITICAL: ULID attribution per doc
    totals = {
        "links": 0,
        "enqueued": 0,
        "dropped": 0,
        "undecided": 0,
        "failed": 0,
        "anchors": 0,
        "in_corpus": 0,
    }
    pending = (
        Pending()
    )  # batch rounds: every doc queues its links' requests, one raise at the end
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        base = doc.get("_source_url", "") or ""
        book = str(doc.get("book", ""))
        s = pending.call(
            enqueue_doc_links,
            _doc_link_content(doc),
            base,
            book,
            grok_client=grok_client,
            source_section_id=book_to_section.get(book.strip().lower(), ""),
        )
        for k in totals:
            totals[k] += int((s or {}).get(k, 0))
    observe(
        "phase3",
        "step",
        status=("warn" if totals["failed"] else "ok"),
        name="link_asset_review",
        links=totals["links"],
        enqueued=totals["enqueued"],
        dropped=totals["dropped"],
        undecided=totals["undecided"],
        failed=totals["failed"],
        anchors=totals["anchors"],
        in_corpus=totals["in_corpus"],
    )
    pending.raise_if_queued()  # batch rounds: the step is pending, the next pass has the answers
    return totals["enqueued"]


def _link_images_to_places(out, grok_client) -> int:
    """M5: classify terrain/aerial document photos and link each to the PlaceID it depicts (creating
    the place when described-but-new). Returns the count linked. Fail-safe."""
    from src.extraction.image_place_link import link_images_to_places

    docs = _load_parsed_docs(out)
    if not docs:
        return 0
    summary = link_images_to_places(docs, out / "places", grok_client=grok_client)
    observe(
        "phase3",
        "step",
        status="ok",
        name="image_place_link",
        terrain=summary.get("terrain", 0),
        linked=summary.get("linked", 0),
        created=summary.get("created", 0),
        skipped=summary.get("skipped", 0),
    )
    return int(summary.get("linked", 0))


def _process_intra_corpus_links(out) -> int:
    """M8: index the links to OTHER ibiblio volumes (src/extraction/corpus_links): per book, the
    volume it is and every volume it cites (ULID-attributed, with chapter and page), then the
    ingestion list of cited volumes not yet in the corpus. Nothing is fetched or uploaded (owner
    2026-11-24). Returns the number of books indexed. Fail-safe."""
    from src.extraction import corpus_links
    from src.extraction.intra_corpus import _corpus_volumes_present

    unreadable: set = set()
    docs = _load_parsed_docs(out, unreadable)
    if not docs:
        return 0
    books, totals = _citations_by_book(docs, _book_section_index(out))
    for book in unreadable & set(books):
        books[book][
            "error"
        ] = True  # a chapter is missing: do not rewrite from the rest
    indexed = sum(
        _index_book(corpus_links, book, entry) for book, entry in books.items()
    )
    present = _corpus_volumes_present(out)
    pending = None
    if present is not None:
        links: list = []
        listing = corpus_links.build_ingest_list(present, links)
        from src.extraction.bibliography_corpus import mark_held

        # the cited records whose work we hold say so; a stale mark is cleared only after a full
        # read
        mark_held(out, links, clear_stale=not listing.get("partial"))
        pending = listing["pending"]
    # present None: the volume scan failed (intra_corpus.volumes_scan_failed already alerted);
    # held volumes are unknown, so no ingest list or held mark is written this run
    observe(
        "phase3",
        "step",
        status="ok" if present is not None else "warn",
        name="intra_corpus_links",
        books=indexed,
        edges=totals["edges"],
        anchors=totals["anchors"],
        cited=totals["cited"],
        volumes_pending=pending,
        note=(
            ""
            if present is not None
            else "volume scan failed (see intra_corpus.volumes_scan_failed): the ingest list "
            "and held marks were skipped; they are rebuilt on the next Phase 3 run"
        ),
    )
    return indexed


def _citations_by_book(docs, book_to_section) -> tuple:
    """Each parsed document's cross-volume edges, grouped by book: (books, totals)."""
    books: dict = {}  # book -> {"source_url", "chapters", "error"}
    totals = {"edges": 0, "anchors": 0, "cited": 0}
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        book = str(doc.get("book", ""))
        source_url = doc.get("_source_url", "") or ""
        s = _doc_citation_edges(doc, source_url, book, book_to_section)
        entry = books.setdefault(
            book, {"source_url": source_url, "chapters": [], "error": False, "info": {}}
        )
        entry["source_url"] = entry["source_url"] or source_url
        for key in ("edition", "copyright_date", "source_key", "source_format"):
            entry["info"][key] = entry["info"].get(key) or doc.get(
                key
            )  # the book's own meta
        entry["chapters"].append(
            {
                "chapter": doc.get("chapter_number"),  # Phase 1's id (chapterN[a-z])
                "chapter_title": doc.get("chapter_title"),
                **_page_range(doc),
                "edges": s["edges"],
            }
        )
        entry["error"] = entry["error"] or bool(s.get("error"))
        totals["edges"] += len(s["edges"])
        totals["anchors"] += int(s.get("anchors", 0))
        totals["cited"] += int(s.get("cited", 0))
    return books, totals


def _page_range(doc) -> dict:
    """The printed pages a parsed document spans (its paragraphs' page numbers)."""
    # a rejoined paragraph's intermediate pages (page_numbers) lie between page_number and page_end
    pages = [
        n
        for p in doc.get("paragraphs") or []
        if isinstance(p, dict)
        for n in (p.get("page_number"), p.get("page_end"))
        if isinstance(n, int) and not isinstance(n, bool)
    ]
    return {"first_page": min(pages), "last_page": max(pages)} if pages else {}


def _doc_citation_edges(doc, source_url: str, book: str, book_to_section) -> dict:
    """The document's corpus-graph edges: from its paragraphs, and from each note's own text
    tagged with the note's number (``reference_number``) and the parsed chapter, so a citation
    can be matched to the bibliography record Phase 2 made from that note."""
    from src.extraction.intra_corpus import process_doc_links

    body = "\n".join(
        p.get("text", "") for p in doc.get("paragraphs") or [] if isinstance(p, dict)
    )
    out = process_doc_links(body, source_url, book, book_to_section=book_to_section)
    # Phase 1 keeps every note of a narrative chapter in ``footnotes`` (with its ``kind``); a
    # chapter that is ONLY notes is written to its own *-endnotes.json, not read here (TODO)
    for fn in doc.get("footnotes") or []:
        if isinstance(fn, dict) and fn.get("text"):
            s = _note_edges(fn, doc, source_url, book, book_to_section)
            out["edges"] += s["edges"]
            for k in ("anchors", "cited"):
                out[k] += s[k]
            out["error"] = out["error"] or s["error"]
    return out


def _note_edges(fn, doc, source_url: str, book: str, book_to_section) -> dict:
    """One note's edges. A note citing several works is split exactly as Phase 2 splits it into
    bibliography records (``bibliography._expand_multidoc_notes``: ``3``, ``3b`` ...), and each
    part's links carry that part's number, so a link is matched to the record of the work it is
    in. Each edge also carries the parsed chapter and book folder Phase 2 names mentions by.
    """
    from src.extraction.bibliography import _expand_multidoc_notes
    from src.extraction.intra_corpus import process_doc_links

    out = {"edges": [], "anchors": 0, "cited": 0, "error": False}
    for part in _expand_multidoc_notes(
        [{"number": fn.get("number"), "text": fn["text"]}]
    ):
        s = process_doc_links(
            part["text"], source_url, book, book_to_section=book_to_section, quiet=True
        )
        for e in s["edges"]:
            e["reference_number"] = str(part.get("number", "")) or None
            e["parsed_chapter"] = doc.get("_parsed_chapter")
            e["parsed_book"] = doc.get("_parsed_book")
        out["edges"] += s["edges"]
        out["anchors"] += s["anchors"]
        out["cited"] += s["cited"]
        out["error"] = out["error"] or s["error"]
    return out


def _index_book(corpus_links, book: str, entry: dict) -> int:
    """Record one book's citations (1), or skip it (0): no name, or a document whose links could
    not be read - rewriting now would drop them, so its last complete index stays."""
    if not book:
        return 0
    if entry["error"]:
        observe_warn(
            "corpus_links",
            "book_skipped",
            book=book[:80],
            note=(
                "a document's links could not be read, so this book's citation index is not "
                "rewritten this run; see the OBSERV intra_corpus.error line and fix the "
                "parsed document"
            ),
        )
        return 0
    corpus_links.record_book(
        book, entry["source_url"], entry["chapters"], entry["info"]
    )
    return 1


def _book_section_index(out):
    """book -> SourceSectionID ULID map (reuse the M5 index builder). Fail-safe -> {}."""
    try:
        from src.extraction.image_place_link import _build_book_section_index

        return _build_book_section_index(out)
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "phase3",
            "book_section_index_failed",
            key=(type(e).__name__,),
            reason=type(e).__name__,
            note="the book's SourceSectionID index could not be built, so images/maps linked "
            "this run carry no origin_SourceSectionID; fix the error and re-run the step",
        )
        return {}


def _recycle_in_doc_maps(ext_config) -> bool:
    """Recycle in-document maps as map-as-source? Its OWN flag: external_maps.enabled also turns on
    the paid OpenSERP web search, which must stay independent of reading the maps already in the
    document. Default off (cost); config.yaml turns it on."""
    return bool(
        ext_config.get("recycle_in_doc_maps", False)
        and ext_config.get("follow_in_doc_links", True)
    )


def _ingest_in_doc_map_links(out, grok_client, ext_config) -> int:
    """Persist parsed docs' maps[] (in-document map links) as Map entities - ALWAYS - and, only when
    external_maps.recycle_in_doc_maps, read each map not read yet with Grok vision and store what it
    shows on its Map record (src/extraction/map_link_source.read_in_doc_maps; one paid vision call
    per map, never repeated). Returns the number of maps read. Fail-safe.
    """
    from src.extraction.map_link_source import persist_map_entities, read_in_doc_maps

    docs = _load_parsed_docs(out)
    if not docs:
        return 0
    summary: dict = {}
    read = _recycle_in_doc_maps(ext_config)
    pending = Pending()  # batch rounds: both calls queue their own requests
    # Step 5a FIRST: the Map records (URL-keyed, cross-chapter footprint), so vision has a record
    # to store its answer on
    pending.call(
        persist_map_entities,
        docs,
        out / "maps",
        download=ext_config.get("download", True),
        output_root=out,
        grok_client=grok_client,
    )
    if read:
        summary = (
            pending.call(
                read_in_doc_maps,
                docs,
                grok_client,
                out / "maps",
                image_timeout=ext_config.get("image_download_timeout", 30),
                allowed_hosts=tuple(ext_config.get("allowed_hosts") or ()),
                max_per_doc=int(ext_config.get("max_recycled_per_doc", 50)),
            )
            or {}
        )
    observe(
        "phase3",
        "step",
        status="ok",
        name="in_doc_map_links",
        docs=len(docs),
        vision=("on" if read else "off(external_maps.recycle_in_doc_maps=false)"),
        links=summary.get("links", 0),
        read=summary.get("read", 0),
        depicted=summary.get("depicted", 0),
        already=summary.get("already", 0),
        skipped=summary.get("skipped", 0),
    )
    pending.raise_if_queued()  # batch rounds: the step is pending, the next pass has the answers
    return int(summary.get("read", 0))


def _recheck_finds(config) -> int:
    """Re-check approved finds by checksum (src/enrichment/find_recheck). Returns finds checked."""
    from src.enrichment.find_recheck import run

    return run(config)


def _drop_infected_photos(out) -> int:
    """Photos ClamAV found infected (the drain deleted the file) leave their records
    (src/enrichment/web_photos.drop_infected_photos). Returns photos removed."""
    from src.enrichment.web_photos import drop_infected_photos

    return drop_infected_photos(out)


def _resolve_equipment_images(out, grok_client, config) -> int:
    """Vision-checked equipment images (src/enrichment/equipment_images). Returns images verified."""
    from src.enrichment.equipment_images import resolve_equipment_images

    counts = resolve_equipment_images(
        out / "equipment",
        grok_client,
        images_per_record=int(config.get("equipment", {}).get("images_per_record", 3)),
    )
    return int(counts.get("verified", 0))


def _read_map_features(out, grok_client, config) -> int:
    """Read the interior of the maps that need it (src/extraction/map_features). Returns the maps
    read."""
    from src.extraction.map_features import read_pending_maps

    return int(read_pending_maps(out, grok_client, config).get("read", 0))


def _repair_map_features(out, config=None) -> int:
    """Provenance and unit repair of the maps read so far (src/extraction/map_feature_repairs), of
    BOOK_NAME's maps when one is set. The fold of map-only groups into real units is report-only
    unless ``maps.repair_fold_apply`` is true. Returns the records changed."""
    from src.extraction.map_feature_repairs import repair_map_features

    settings = (config or {}).get("maps") or {}
    counts = repair_map_features(
        out,
        apply_fold=settings.get("repair_fold_apply") is True,
        book=os.environ.get("BOOK_NAME"),
    )
    return sum(
        counts.get(k, 0)
        for k in (
            "maps_written",
            "features_written",
            "groups_folded",
            "person_mentions_added",
        )
    )


def _fill_map_feature_coordinates(out) -> int:
    """Rebuild each map's geometry from the places' coordinates (after the geocoder has run)."""
    from src.extraction.map_feature_links import fill_coordinates

    return fill_coordinates(out)


def _link_image_dates_places(out) -> int:
    """Fill each document image's place and date (src/extraction/image_date_place). Returns the
    images changed."""
    from src.extraction.image_date_place import link_image_dates_places

    return int(link_image_dates_places(out).get("changed", 0))


def _resolve_pending_image_map_vision(out, grok_client, config) -> int:
    """Run the deferred Grok map-vision check on pending images. Returns maps created."""
    from src.extraction.image_map_vision import resolve_pending

    counts = resolve_pending(
        out, grok_client, download=config.get("images", {}).get("download", True)
    )
    return int(counts.get("map", 0))


def _bibliography_resolve_config(config: dict) -> dict:
    """Config for ``resolve_bibliography_dir`` - ONE definition for both call sites. Every
    supplemental search (NARA, archive.org, Gutenberg, OpenSERP, Grok LLM search) is a Phase 3
    concern; Phase 2 performs none."""
    supplemental = config.get("supplemental_material", {})
    return {
        "nara_api_key": config.get("api", {}).get("nara_api_key"),
        "search_gutenberg": supplemental.get("search_gutenberg", True),
        "search_archive_org": supplemental.get("search_archive_org", True),
        "llm_search": supplemental.get("llm_search", True),
        "search_open_library": supplemental.get("search_open_library", True),
        "use_openserp": supplemental.get("use_openserp", False),
        "openserp_url": config.get("external_maps", {}).get(
            "openserp_url", "http://localhost:7001"
        ),
    }


def _run_enrichment_steps(
    args, config, grok_client, source_stats, max_workers, step_batches=None
) -> int:
    """One pass over every Phase 3 step, in order. Returns the items enriched in this pass.

    Under ``--batch`` a pass QUEUES what it cannot answer from the cache (``BatchModeCollecting``,
    a step then leaves that record unstamped) and the rounds loop (``_run_batch_rounds``) repeats
    the pass until nothing is queued: every step is stamp-driven, so a repeat only does what is
    left. ``step_batches`` (``StepBatches``) submits what a step queued as soon as it ends.
    """
    total_enriched = 0

    def _run_step(name: str, fn) -> int:
        count = run_enrichment_step(source_stats, name, fn)
        if step_batches is not None:
            step_batches.after_step(name, count)
        return count

    if step_batches is not None:  # for the steps not run through _run_step (geocoding)
        _run_step.after_step = step_batches.after_step  # type: ignore[attr-defined]

    # D29: the open-source blocklists the link check reads first (downloaded at most once a day,
    # before any step fetches a URL; a failure keeps the last index and is said)
    from src.utils import open_blocklists

    _run_step(
        "link_lists", open_blocklists.refresh
    )  # lists fetched: not records enriched

    # Enrich people — MOVED TO PHASE 2. All Grokipedia/Wikipedia people enrichment
    # (bio text + Wikipedia portrait images + award citations) is now committed
    # natively by the Phase-2 people extractor (src/extraction/people.py ->
    # enrich_biographies.enrich_person_from_sources). Phase 3 owns only OTHER external
    # people enrichment (OpenSERP, below). The former '[phase3 step 1/6] Enriching
    # people' call (enrich_people_data/enrich_all_people) is intentionally removed;
    # those functions remain defined for standalone/CLI + test use.

    # Enrich people groups — STRUCTURED org-history facts (unit_type, nationality,
    # commanding officers, operations) via a Grok extract_json, promoted into spec
    # fields. This is the groups analogue of place hierarchy/names: structured
    # reference facts, NOT descriptive Grokipedia/Wikipedia text+images. The latter
    # (wikipedia_url/extract/images) moved to PHASE 2 (people_groups extractor →
    # enrich_group_from_wikipedia). This structured-facts enrichment therefore stays
    # in Phase 3, mirroring the rule that place hierarchy/names remain in Phase 3.
    if not args.people_only:
        groups_dir = args.output_dir / "people_groups"
        total_enriched += _run_step(
            "people_groups",
            lambda: enrich_groups_data(
                groups_dir,
                grok_client,
                max_items=args.max_items,
                max_workers=max_workers,
            ),
        )

    # Enrich places
    if not args.people_only:
        total_enriched += _enrich_places_and_geocode(
            args, grok_client, max_workers, _run_step, source_stats
        )

    # Enrich bibliography (ISBN, copyright, archive URLs)
    if not args.people_only:
        logger.info("[phase3 step 4/6] Enriching bibliography")
        _update_lock_status("step 4/6: enriching bibliography")
        bib_dir = args.output_dir / "bibliography"
        supplemental_config = config.get("supplemental_material", {})
        total_enriched += _run_step(
            "bibliography",
            lambda: enrich_bibliography(bib_dir, supplemental_config, grok_client),
        )

        # Resolve bibliography sources (NARA, Archive.org, LOC)
        resolve_config = _bibliography_resolve_config(config)
        resolve_stats: dict = {}

        def _resolve_bib() -> int:
            # imported inside the step: an import failure is this step's failure (run_step
            # records it), not a crash of the whole phase
            from src.enrichment.bibliography_resolver import resolve_bibliography_dir

            resolve_stats.update(
                resolve_bibliography_dir(
                    bib_dir, grok_client, resolve_config, max_items=args.max_items
                )
            )
            return resolve_stats.get("resolved", 0)

        total_enriched += _run_step("bibliography_resolve", _resolve_bib)
        _note_resolve_stats(source_stats, "bibliography_resolve", resolve_stats)
        # D37-4: exact matches are downloaded and kept; a small one is ingested at once
        from src.enrichment import exact_download

        total_enriched += _run_step(
            "exact_downloads", lambda: exact_download.run(bib_dir, resolve_config)
        )

    # Equipment Wikipedia enrichment (text + images) now runs in PHASE 2, committed
    # natively by the extractor (src/extraction/equipment.py). It is intentionally NOT a
    # Phase-3 step anymore: Phase 2 owns ALL Grokipedia/Wikipedia enrichment; Phase 3
    # owns only OTHER external enrichment (geocoding, NOAA, OpenSERP, NARA).

    # Groups Wikipedia enrichment (text + images) now runs in PHASE 2, committed
    # natively by the extractor (src/extraction/people_groups.py). It is intentionally
    # NOT a Phase-3 step anymore: Phase 2 owns ALL Grokipedia/Wikipedia enrichment;
    # Phase 3 owns only OTHER external enrichment (geocoding, NOAA, OpenSERP, NARA).

    # Document media (in-doc maps + deferred map vision) — independent of OpenSERP.
    if not args.people_only:
        total_enriched += _run_document_media_steps(
            args, config, grok_client, _run_step
        )

    # OpenSERP enrichment (images, academic sources) — requires OpenSERP running
    if not args.people_only and config.get("supplemental_material", {}).get(
        "use_openserp", False
    ):
        total_enriched += _run_openserp_enrichment(args, config, grok_client, _run_step)

    # Document links, photos and the provenance stamp - not web search, never gated by OpenSERP
    if not args.people_only:
        total_enriched += _run_document_link_steps(args, config, grok_client, _run_step)
        late = _geocode_late_places(args, grok_client, source_stats)
        _after_step(_run_step, "geocode_new_places", late)
        total_enriched += late
        # the places a map shows are geocoded by now: their features get their geometry (D23)
        total_enriched += _run_step(
            "map_feature_coordinates",
            lambda: _fill_map_feature_coordinates(args.output_dir),
        )

    # Photos whose file ClamAV deleted leave their records (every run, every record: not gated)
    _run_step("infected_photos", lambda: _drop_infected_photos(args.output_dir))

    # Approved finds whose re-check is due: unchanged -> recorded, changed -> queued for review
    # (no Grok request). Not a web search, so not gated by use_openserp; capped per run.
    if not args.people_only:
        _run_step("find_recheck", lambda: _recheck_finds(config))

    # Equipment images: candidates for SPECIFIC equipment only (qualified Wikipedia article +
    # any OpenSERP candidates above), each confirmed by Grok vision; generic records are cleaned.
    # NOT gated by use_openserp (it is not a web search). Never skipped; leftovers alert.
    if not args.people_only:
        total_enriched += _run_step(
            "equipment_images",
            lambda: _resolve_equipment_images(args.output_dir, grok_client, config),
        )

    # Observed weather (supplements Open-Meteo): the pinned GHCN-Daily copy first (D25-N), then the
    # NOAA API for years that are not pinned (needs a key). With neither, the step logs and skips.
    if not args.people_only:
        noaa_token = config.get("api", {}).get("noaa_api_token", "")
        logger.info("[phase3 step 6/6] observed weather (pinned GHCN-Daily / NOAA)")
        _update_lock_status("step 6/6: enriching weather (NOAA)")
        weather_dir = args.output_dir / "weather"

        def _observed_weather() -> int:
            from src.enrichment.ghcnd import enrich_weather_observed

            return enrich_weather_observed(weather_dir, noaa_token, args.max_items or 0)

        if weather_dir.exists():
            total_enriched += _run_step("noaa_weather", _observed_weather)
        else:
            observe_info(
                "phase3",
                "noaa_weather_skipped",
                note="no weather records in this book's output (no output/weather directory), "
                "so the observed-weather step did nothing; expected only for a book with no "
                "dated weather",
                weather_dir=str(weather_dir),
            )

    # D38: every sub-event lists the ids of every entity it mentions. LAST, so it sees the final
    # records (geocoding, images, merges, dropped photos). No Grok call; not an enrichment count.
    # D8/D9: each cited source's sourcing label first, so the link pass can list it on the
    # sub-events that cite it (and label each sub-event). Deterministic; no Grok call.
    # Awards from the book's award lists (Appendix I: DSC recipients) for every person, and the
    # citation looked up for each person given one. Deterministic (no Grok call).
    _run_step("award_lists", lambda: _award_lists(args.output_dir))
    _run_step("source_labels", lambda: _label_sources(args.output_dir))
    _run_step("sub_event_links", lambda: _link_sub_events(args.output_dir))

    return total_enriched


def _run_summary() -> dict:
    from src.utils import phase3_summary

    return phase3_summary.snapshot()


def _service_outages() -> dict:
    from src.utils import service_outage

    return service_outage.this_run()


def _write_phase_results(output_dir: Path, payload: dict) -> None:
    """The one writer of ``.phase_results.json`` (the entrypoint reads it: notification, and for a
    run that stops early ``pending_batch`` / ``incomplete``)."""
    from src.utils.file_lock import write_json_with_lock

    # crash-atomic (temp + fsync + os.replace): a SIGTERM mid-write must not lose the run's
    # errored_sources / corrupt_records / service_outages. A dotfile is a control file, not an
    # entity record: the schema guard does not apply and nothing is stamped into it.
    if not write_json_with_lock(output_dir / ".phase_results.json", payload):
        observe_error(
            "phase3",
            "phase_results_not_written",
            note=".phase_results.json was refused by the write guard; the entrypoint will not see "
            "this run's results - check the guard alert above and re-run the phase",
            output_dir=str(output_dir),
        )


def _stat_enriched(source_stats: dict, name: str) -> int:
    """What a step enriched in the earlier passes of this run (rounds repeat the pass)."""
    st = source_stats.get(name)
    return int(st.get("enriched", 0) or 0) if isinstance(st, dict) else 0


def _sources_with(source_stats: dict, status: str) -> list:
    """The steps whose status is ``status`` ("error": raised; "pending": requests set aside)."""
    return sorted(
        n
        for n, st in source_stats.items()
        if isinstance(st, dict) and st.get("status") == status
    )


def _results_note(args, enriched: int, source_stats: dict, **fields) -> None:
    """The results file of a run that stops before its end (hand-off, round cap): what the
    entrypoint reads, plus the steps' stats so a failed step is not lost."""
    _write_phase_results(
        args.output_dir,
        {
            "enriched": enriched,
            "source_stats": source_stats,
            "errored_sources": _sources_with(source_stats, "error"),
            "pending_sources": _sources_with(source_stats, "pending"),
            "corrupt_records": _corrupt_record_names(),
            **fields,
        },
    )


DEFAULT_PHASE3_MAX_ROUNDS = 100  # owner 2026-12-14: "I don't care how many rounds"


class RoundsOverCap(Exception):
    """A step's batch would pass the round cap (alerted): the run stops incomplete."""


def new_rounds(config: dict):
    """The run's batch rounds: every submission (a step's, or a pass's remainder) is a round;
    ``batch.phase3_max_rounds`` (default ``DEFAULT_PHASE3_MAX_ROUNDS``) is only the runaway guard
    (alerted; scripts/approve_batch_rounds.py allows more)."""
    from src.utils.batch_rounds import BatchRounds, first_round_from_env

    batch_cfg = config.get("batch", {}) or {}
    return BatchRounds(
        scope=os.environ.get("BOOK_NAME", "all"),
        phase="phase3",
        cap=int(batch_cfg.get("phase3_max_rounds", DEFAULT_PHASE3_MAX_ROUNDS)),
        first=first_round_from_env(),
        max_attempts=int(batch_cfg.get("max_request_attempts", 3)),
    )


_FIRED_NAMES: dict = {}  # batch id -> name, of the batches this process fired


def fire_round(
    grok_client, rounds, label: str = "", fired: Optional[list] = None
) -> list:
    """Submit what the client collected as round ``rounds.count`` WITHOUT waiting
    (``GrokClient.fire_batch``) and hand each batch to the poller at once (job row ``pending``):
    the poller retrieves and caches its answers while this task goes on collecting and
    submitting. The round is in the name ("-r<n>-"; ``batch_rounds.round_of``). Each batch is
    marked and appended to ``fired`` the moment it is handed off (before a later part of a split
    round is submitted), so one that is paid is never lost track of. Returns the batch ids still
    being answered."""
    from src.utils.job_queue import update_job_status

    book = os.environ.get("BOOK_NAME", "all")
    queued = len(getattr(grok_client._batch_collector, "requests", None) or [])
    # never a "-r<n>-" of its own
    label = re.sub(r"[^a-z0-9_]", "_", label.lower())[:40]
    suffix = (f"-{label}" if label else "") + f"-r{rounds.count}-{queued}reqs"
    logger.info(
        "[phase3] Batch round %d%s: submitting %d requests (not waiting: the poller collects "
        "the answers)",
        rounds.count,
        f" ({label})" if label else "",
        queued,
    )
    fired = [] if fired is None else fired
    handed: list = []

    def to_poller(batch_id: str, batch_name: str = "") -> None:
        handed.append(batch_id)
        fired.append(batch_id)
        _FIRED_NAMES[batch_id] = batch_name  # the hand-off names the batch it leaves
        update_job_status(
            batch_id, "pending"
        )  # the poller's now, not when this task ends

    # in the book's scope: answers of requests queued outside it are cached where the
    # re-run reads them (each request also records its own book at queue time)
    with book_scope(os.environ.get("BOOK_NAME")):
        grok_client.fire_batch(
            f"phase3-{book}"[: 128 - len(suffix)] + suffix, on_fired=to_poller
        )
    observe(
        "batch",
        "fired",
        round=rounds.count,
        step=label or "end_of_pass",
        requests=queued,
        batches=len(handed),
        book=book,
    )
    return handed


class StepBatches:
    """Submit what a step queued as soon as the step ends, and go on (owner 2026-12-14: "these
    jobs need to be batched"; "I don't care how many rounds"; "as they accumulate, we should be
    submitting more"): a step that leaves ``batch.min_requests`` or more requests queued is a round
    of its own, fired without waiting (``fire_round``); later steps' rounds go out while earlier
    ones are still being answered. Fewer stay queued for the next step or the pass's end. A request
    already in a fired batch is never queued again (``GrokClient._awaiting_ids``). A stop loses at
    most one step's collection, not the whole pass's."""

    def __init__(self, grok_client, rounds, min_requests: int):
        self.grok, self.rounds = grok_client, rounds
        self.min_requests = max(1, min_requests)
        self.fired: list = []  # batch ids fired this pass, being answered by the poller
        self.enriched = 0  # items enriched in the current pass (a hand-off reports it)

    def after_step(self, name: str, count: int) -> None:
        self.enriched += count or 0
        collector = getattr(self.grok, "_batch_collector", None)
        if not getattr(self.grok, "batch_mode", False) or collector is None:
            return
        self.rounds.drop_stuck(collector)
        queued = list(getattr(collector, "requests", None) or [])
        if len(queued) < self.min_requests:
            return
        if not self.rounds.admit(queued, self.grok):  # alerted: no more spend
            raise RoundsOverCap(name)
        fire_round(self.grok, self.rounds, label=name, fired=self.fired)

    def new_pass(self) -> None:
        self.fired, self.enriched = [], 0


def wait_for_fired(batch_ids: list, minutes: float, poll_s: float = 30.0) -> list:
    """The fired batches still not answered after waiting up to ``minutes`` (their job rows:
    ``job_queue.SETTLED_STATUSES``); [] when every one is in. An unreadable row counts as not
    answered (the hand-off then leaves it to the poller)."""
    from src.utils.job_queue import SETTLED_STATUSES, job_statuses

    ends = time.monotonic() + minutes * 60
    while True:
        try:
            statuses = job_statuses(batch_ids)
        except Exception as e:  # noqa: BLE001 - said; the batches stay the poller's
            observe_warn(
                "batch",
                "fired_status_unreadable",
                error=type(e).__name__,
                note="the fired batches' job rows could not be read: the run hands them to "
                "the poller instead of waiting (check DynamoDB access)",
            )
            return list(batch_ids)
        open_ = [b for b in batch_ids if statuses.get(b) not in SETTLED_STATUSES]
        if not open_ or time.monotonic() >= ends:
            return open_
        time.sleep(poll_s)


def _stopped_early(
    args, enriched: int, source_stats: dict, stop: Exception, rounds, fired=()
) -> int:
    """The exit code of a run a batch round ended early, its results file written: handed to the
    poller (75: ``fired`` - the batches still being answered; the last one answered resumes the
    run) or over the round cap (1)."""
    from src.utils.batch_api import BatchPending
    from src.utils.batch_rounds import HANDED_OFF_EXIT

    fired = list(fired)
    if isinstance(stop, BatchPending):
        logger.info("[phase3] %s: handed to the poller", stop)
        _results_note(
            args,
            enriched,
            source_stats,
            pending_batch=stop.batch_id,
            pending_batch_name=stop.batch_name,
            fired_batches=fired or [stop.batch_id],
        )
        return HANDED_OFF_EXIT
    logger.error("[phase3] over the batch round cap: stopped incomplete")
    _results_note(
        args,
        enriched,
        source_stats,
        incomplete=f"batch rounds over cap ({rounds.cap})",
        fired_batches=fired,
    )
    return 1


def _end_of_pass(grok_client, rounds, step_batches) -> bool:
    """Fire what the pass left queued (fewer than ``batch.min_requests`` are answered live by
    ``fire_batch``). False when the pass neither fired nor queued anything: the rounds are
    done."""
    rounds.drop_stuck(grok_client._batch_collector)
    queued = list(getattr(grok_client._batch_collector, "requests", None) or [])
    if queued:
        if not rounds.admit(queued, grok_client):  # alerted: no more spend
            raise RoundsOverCap("end of pass")
        fire_round(grok_client, rounds, fired=step_batches.fired)
    return bool(queued or step_batches.fired)


def _run_batch_rounds(
    args,
    config,
    grok_client,
    source_stats,
    max_workers,
    enriched: int,
    rounds=None,
    step_batches=None,
) -> Tuple[int, Optional[int]]:
    """Fire what the pass left queued, wait for the pass's batches, repeat the whole pass on the
    answers, until a pass fires and queues nothing. Returns ``(enriched, stop_code)``.
    ``stop_code`` is None when no round is left to run; a step that still has requests set aside
    is then ``pending`` and ``_exit_for_steps`` keeps its book queued. Otherwise it is the exit
    code of a run that ends early:

    - the pass's batches not all answered within the in-task wait: ``HANDED_OFF_EXIT`` (75),
      ``fired_batches`` in the results file; the poller retrieves each, and the LAST one answered
      resumes the run (``ecs_entrypoint._load_retrieved_answers``);
    - over the round cap (alerted; a human can approve more): exit 1, ``incomplete`` in the results.

    Requests submitted ``batch.max_request_attempts`` times without an answer are set aside.
    """
    import time as _time

    from src.utils.batch_api import (
        BatchCollector,
        BatchPending,
        batch_min_requests,
        in_task_wait_minutes,
    )

    # The task waits for a pass's batches up to batch.in_task_wait_minutes (the poller retrieves
    # them meanwhile); any not answered by then are left to the poller and the run resumes (75).
    wait_minutes = in_task_wait_minutes(config)
    rounds = rounds or new_rounds(config)
    if step_batches is None:
        step_batches = StepBatches(grok_client, rounds, batch_min_requests(config))
    started = _time.monotonic()
    while True:
        try:
            if not _end_of_pass(grok_client, rounds, step_batches):
                break
        except RoundsOverCap as stop:
            return enriched, _stopped_early(
                args, enriched, source_stats, stop, rounds, step_batches.fired
            )
        still = wait_for_fired(step_batches.fired, wait_minutes)
        if still:
            pending = BatchPending(still[-1], _FIRED_NAMES.get(still[-1], ""))
            return enriched, _stopped_early(
                args, enriched, source_stats, pending, rounds, still
            )
        step_batches.new_pass()
        forget = getattr(grok_client, "forget_awaiting", None)
        if forget is not None:  # every fired batch settled: a miss may be asked again
            forget()
        grok_client.batch_mode = True  # the next pass queues what these answers unlock
        grok_client._batch_collector = BatchCollector()
        try:
            enriched += _run_enrichment_steps(
                args, config, grok_client, source_stats, max_workers, step_batches
            )
        except RoundsOverCap as stop:
            return enriched + step_batches.enriched, _stopped_early(
                args,
                enriched + step_batches.enriched,
                source_stats,
                stop,
                rounds,
                step_batches.fired,
            )
    rounds.complete(_time.monotonic() - started)
    grok_client.batch_mode = False
    grok_client._batch_collector = None
    waiting = _sources_with(source_stats, "pending")
    if waiting:
        observe_error(
            "phase3",
            "steps_pending",
            steps=",".join(waiting),
            note="these steps still had requests set aside after the last round (see the "
            "set-aside alert); their records are not stamped and the next run asks again",
        )
    return enriched, None


def main():
    """Main entry point."""
    args = _parse_phase3_args()

    # Load config for logging settings
    base_dir = Path(__file__).parent
    config = load_config(base_dir / "config.yaml")
    log_config = config.get("logging", {})

    # Setup logging with file output
    logger = setup_logging(
        level=args.log_level,
        log_file=log_config.get("file"),
        console=log_config.get("console", True),
    )

    if not args.output_dir.exists():
        logger.error(f"Output directory not found: {args.output_dir}")
        return 1

    logger.info("Phase 3: starting enrichment (%s)", args.output_dir)

    # NOTE: Phase 3 is intentionally a WHOLE-CORPUS, run-until-done job — it
    # geocodes every place, fetches weather for every event, resolves every
    # citation/archive reference, etc. Unlike Phase 2 (which is scoped to one book
    # and must not silently fan out to the whole corpus), Phase 3 enriching the
    # entire corpus is the entire point, so there is NO scoped-intent to protect and
    # NO corpus-size ceiling here. Its safety against runaway cost is structural:
    # it processes per entity type with an optional --max-items cap and SKIPS
    # already-enriched records (idempotent + resumable), so re-runs converge and a
    # partial run simply resumes. (A size tripwire here aborted every legitimate
    # single-book run, since one book easily exceeds 50 total entity records.)

    from src.utils.validation_stats import reset_stats as _reset_val_stats

    _reset_val_stats()
    from src.utils import service_outage

    service_outage.reset()  # this run's outages only (D37-5)
    from src.utils.entity_records import reset_corrupt_records

    reset_corrupt_records()  # task 1.2f PART 2: corrupt records found this run hold the book
    from src.utils.link_policy import log_policy

    log_policy()  # task 1.9: what this run trusts and how far links are followed

    if args.max_items:
        logger.info(f"Limiting to {args.max_items} items per entity type")
    if args.no_references:
        logger.info("Reference following disabled")

    # Initialize Grok client
    grok_client = GrokClient(args.cache_dir, batch_mode=args.batch)
    if args.batch:
        logger.info(
            "Batch mode enabled — collecting requests for xAI Batch API (50%% off)"
        )

    max_workers = config.get("concurrency", {}).get("max_enrichment_workers", 6)

    # C3: per-source enrichment stats so "complete" reflects partial success +
    # previously-swallowed failures surface to the operator (via .phase_results.json
    # -> completion notification -> email + Slack). C2: a source that throws is
    # LOGGED + recorded as errored, never silently swallowed and never aborts the
    # rest of Phase 3.
    source_stats: dict = {}

    rounds = step_batches = None
    if args.batch:  # each step's queued requests are fired when the step ends
        from src.utils.batch_api import batch_min_requests

        rounds = new_rounds(config)
        step_batches = StepBatches(grok_client, rounds, batch_min_requests(config))
    stop_code = None
    try:
        total_enriched = _run_enrichment_steps(
            args, config, grok_client, source_stats, max_workers, step_batches
        )
    except RoundsOverCap as stop:
        assert step_batches is not None  # a round needs --batch
        return _stopped_early(
            args, step_batches.enriched, source_stats, stop, rounds, step_batches.fired
        )
    logger.info("Phase 3 complete: %d total items enriched", total_enriched)
    grok_client.log_cache_stats()

    # Batch mode: submit what the pass queued, repeat the pass on the answers, until a pass queues
    # nothing (rounds: a later question can depend on an earlier answer).
    if args.batch:
        total_enriched, stop_code = _run_batch_rounds(
            args,
            config,
            grok_client,
            source_stats,
            max_workers,
            total_enriched,
            rounds,
            step_batches,
        )
        if stop_code is not None:  # handed to the poller, or over the round cap
            return stop_code
    handed_off = _hand_off_to_workers(args, config, total_enriched, source_stats)
    if handed_off is not None:
        return handed_off

    from src.utils.http_pool import close_session

    close_session()

    # Write results for entrypoint notification
    entity_counts = {}
    for subdir in PHASE3_COUNTED_ENTITY_DIRS:
        d = args.output_dir / subdir
        if d.exists():
            entity_counts[subdir] = len(
                [f for f in d.glob("*.json") if f.name != "index.json"]
            )
    errored_sources = _sources_with(source_stats, "error")
    if errored_sources:
        logger.error(
            "Phase 3: %d enrichment source(s) FAILED: %s",
            len(errored_sources),
            ", ".join(errored_sources),
        )
    _write_phase_results(
        args.output_dir,
        {
            "enriched": total_enriched,
            "entity_counts": entity_counts,
            # C3: per-source stats + explicit failure list so "complete"
            # reflects partial success and previously-swallowed failures reach
            # the operator via the completion notification (email + Slack).
            "source_stats": source_stats,
            "errored_sources": errored_sources,
            # steps that still had requests set aside after the last batch round
            "pending_sources": _sources_with(source_stats, "pending"),
            # stored records found corrupt this run (entity_records.load_record): the
            # book is held for the operator (EXIT_DATA_CORRUPT)
            "corrupt_records": _corrupt_record_names(),
            # D37-5: the services that failed / answered this run (the wrapper re-queues a book
            # whose sources were down: src/utils/source_outages)
            "service_outages": _service_outages(),
            # the run's search health and repeating per-item warnings: the completion notice's
            # degraded / skipped lines (src/utils/phase3_summary)
            "run_summary": _run_summary(),
        },
    )

    from src.utils.validation_stats import write_validation_stats as _write_val_stats

    # no deferred_flags on purpose: semantic_flags.RESOLVED_IN_PHASE3 (geo_missing_coords) is
    # resolved BY this phase, so after it the flag is a real signal and must alert (Phase 2 passes it)
    _write_val_stats(args.output_dir)
    # Referential-integrity repair + validate_phase3:
    #   • ECS/S3 run (S3_BUCKET set): do NOT run here. The local tree is synced to S3 AFTER this
    #     process exits (ecs_entrypoint._final_sync), which would clobber any S3-side repair, and
    #     this process's local tree lacks output/content (events) -> false EventID danglers. It runs
    #     DURABLY post-sync in ecs_entrypoint._phase3_durable_referential_fix (complete S3 corpus).
    #   • Pure-local/direct run (no S3_BUCKET): run it HERE — the local output tree is complete and
    #     authoritative (no trailing sync to clobber it), so a developer invoking the script directly
    #     still gets enforcement + validation.
    import os as _os

    if not _os.environ.get("S3_BUCKET"):
        _run_local_end_checks(args.output_dir)
    return _exit_for_steps(source_stats)


def _raised_step_stats(e: BaseException) -> dict:
    """The stats of a step that RAISED (a step failure: the book stays queued, owner
    2026-11-18). ``corrupt`` marks one stopped by the book's own bad data
    (``stop_cause.RecordCorrupt``), which holds the book instead."""
    from src.utils.stop_cause import is_data_corruption

    return {
        "enriched": 0,
        "status": "error",
        "error": collapse_text(e, 300),
        # data corruption cannot be fixed by a retry: the book is held (owner 2026-11-18)
        "corrupt": is_data_corruption(e),
    }


def _run_local_end_checks(output_dir) -> None:
    """The end-of-phase checks for a run with no S3 (the ECS task runs them on the post-sync
    corpus instead). A check that cannot run, or a validation that fails, is said loudly: the
    output is otherwise unchecked."""
    from src.utils.observe import observe_error

    def _not_run(check: str, e: Exception) -> None:
        observe_error(
            "phase3",
            "local_check_not_run",
            note=f"the {check} check could not run, so this output is unchecked. Run it by hand "
            "(python -m scripts.validate_phase3 --output-root <dir>, scripts/validate_provenance.py)",
            check=check,
            error=type(e).__name__,
        )

    try:
        from src.utils.referential_integrity import run_for_phase as _ref_enforce

        _ref_enforce(output_dir, phase="Phase 3 (local)")
    except Exception as e:  # noqa: BLE001 - enforcement must never crash a phase
        _not_run("referential_integrity", e)
    try:
        from src.utils.provenance_integrity import run_for_phase as _prov_enforce

        _prov_enforce(output_dir, phase="Phase 3 (local)")
    except Exception as e:  # noqa: BLE001 - enforcement must never crash a phase
        _not_run("provenance", e)
    try:
        from scripts.validate_phase3 import run as _validate_phase3

        rc = _validate_phase3(str(output_dir), strict_coverage=False)
        logger.info("Post-Phase-3 validation exit=%d (0=pass, 1=fail)", rc)
    except Exception as e:  # noqa: BLE001 - validation must not crash a phase
        _not_run("validate_phase3", e)
        return
    if rc != 0:
        observe_error(
            "phase3",
            "validation_failed",
            note="the Phase 3 validation found hard failures (the FAIL lines above '=== PHASE3 "
            "VALIDATION FAIL' in this log). Fix the records or the step that wrote them, then "
            "re-run Phase 3",
            exit_code=rc,
        )


class _StepLogTally(logging.Handler):
    """Counts WARNING and ERROR lines logged while one step runs, so the step's summary can tell
    "enriched=0, nothing to do" from "enriched=0, every item failed in a handler that only logs".
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.warnings = 0
        self.errors = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.ERROR:
            self.errors += 1
        else:
            self.warnings += 1


RESOLVE_STAT_KEYS = ("errors", "backend_down", "not_found", "queued", "pending")


def _note_resolve_stats(source_stats: dict, name: str, stats: dict) -> None:
    """Keep the bibliography resolver's failure counts next to the step's resolved count (a count
    alone hides a run that lost citations) and alert, from the step, when any citation errored:
    its record is retried next run, so the step stays ok (record failures do not fail a step,
    owner 2026-11-18), but the run's results name the loss. Nothing to note if the step raised
    (its error is already the step's status) or queued for the batch."""
    entry = source_stats.get(name)
    if not stats or not isinstance(entry, dict) or entry.get("status") != "ok":
        return
    entry.update({k: int(stats.get(k, 0)) for k in RESOLVE_STAT_KEYS})
    if entry["errors"] > 0:
        from src.utils.observe import observe_error

        observe_error(
            "phase3",
            "bibliography_resolve_errors",
            escalate=False,  # bibliography.resolve_anomaly already alerted the operator
            errors=entry["errors"],
            resolved=entry.get("enriched", 0),
            note="citations were lost in this step (see the bib.resolve_failed lines); they "
            "are retried next run, fix the cause if they repeat",
        )


def _step_count(result) -> Tuple[int, str]:
    """(enriched count, the result's type name when it is not a count)."""
    if isinstance(result, bool) or not isinstance(result, int):
        geocoded = getattr(result, "geocoded", None)
        if isinstance(geocoded, int):
            return geocoded, ""
        return 0, type(result).__name__
    return result, ""


def run_enrichment_step(source_stats: dict, name: str, fn) -> int:
    """Run one enrichment source; record enriched/status/error in ``source_stats``. Returns the
    enriched count (0 on error). Never raises - a failed source is captured, logged, and
    surfaced, not swallowed. ``corrupt`` marks a step stopped by the book's own bad data
    (``stop_cause.RecordCorrupt``), which holds the book. Emits ``OBSERV phase3.step_start`` and
    one ``OBSERV phase3.step`` per source with the warnings/errors logged while it ran and its
    duration, so the whole Phase-3 hand-off is visible in one query. A step that returns something
    other than a count is said (``result=<type>``). A failed step is logged status=error but not
    sent on its own: the run's failure alert (exit code 82, ``_notify_failure``) names it.
    """
    from src.utils.observe import observe, observe_error

    from src.utils import phase3_summary

    tally = _StepLogTally()
    root = logging.getLogger()
    observe("phase3", "step_start", name=name)
    phase3_summary.record_progress(
        name, "running", source_stats
    )  # the heartbeat's "now"
    started = time.monotonic()
    root.addHandler(tally)
    try:
        count, odd = _step_count(fn())
        status = "ok"
    except BatchModeCollecting:
        # requests were queued for the batch: not an answer and not a failure (the next round
        # asks again; a step that is still pending when the rounds end is reported)
        count, odd, status = 0, "", "pending"
    except Exception as e:  # noqa: BLE001 - capture + surface, don't abort Phase 3
        logger.error("Enrichment source '%s' FAILED: %s", name, e, exc_info=True)
        source_stats[name] = _raised_step_stats(e)
        observe_error(
            "phase3",
            "step",
            escalate=False,
            note="the step stopped part-way; this run's failure alert names it and the book is "
            "retried (or held when corrupt=True)",
            name=name,
            enriched=0,
            corrupt=source_stats[name]["corrupt"],
            error=collapse_text(e, 120),
            warnings=tally.warnings,
            errors=tally.errors,
            seconds=round(time.monotonic() - started, 1),
        )
        return 0
    finally:
        root.removeHandler(tally)
    # rounds repeat the pass: the step's total is every pass's count
    source_stats[name] = {
        "enriched": count + _stat_enriched(source_stats, name),
        "status": status,
    }
    phase3_summary.record_progress(name, "done", source_stats)
    observe(
        "phase3",
        "step",
        status=(
            "warn" if odd or (status == "ok" and not count and tally.errors) else "ok"
        ),
        note=(
            f"the step returned a {odd}, not a count: its enriched number is unknown"
            if odd
            else (
                "nothing was enriched and the step logged errors: read them above"
                if status == "ok" and not count and tally.errors
                else ""
            )
        ),
        name=name,
        enriched=count,
        outcome=status,
        result=odd or None,
        warnings=tally.warnings,
        errors=tally.errors,
        seconds=round(time.monotonic() - started, 1),
    )
    return count


def _corrupt_record_names(limit: int = 50) -> list:
    """The corrupt records found this run, as ``<entity>/<file>`` (at most ``limit``; then an
    "... and N more" entry so the list never looks complete when it is not)."""
    from src.utils.entity_records import corrupt_records

    found = corrupt_records()
    names = ["/".join(Path(p).parts[-2:]) for p in found[:limit]]
    if len(found) > limit:
        names.append(f"... and {len(found) - limit} more")
    return names


def _exit_for_steps(source_stats: dict) -> int:
    """0 when every step finished. A step that raised means part of its work was never
    attempted, so the book must not be marked finished (owner 2026-11-18): EXIT_STEP_FAILED (the
    book stays queued and is retried), or EXIT_DATA_CORRUPT when the cause was bad data (held
    for the operator: a retry cannot fix it)."""
    from src.utils import stop_cause
    from src.utils.entity_records import corrupt_records

    failed = [s for s in source_stats.values() if s.get("status") == "error"]
    # a step that skipped a corrupt record went on with the rest, but the book is not done: a
    # retry cannot repair the record (task 1.2f PART 2)
    if corrupt_records() or any(s.get("corrupt") for s in failed):
        return stop_cause.EXIT_DATA_CORRUPT
    # a step still ``pending`` at the END of the run had requests set aside by the rounds loop
    # (nothing else leaves one pending): its records are unstamped, so the book is not finished
    pending = [s for s in source_stats.values() if s.get("status") == "pending"]
    if failed or pending:
        return stop_cause.EXIT_STEP_FAILED
    return 0


if __name__ == "__main__":
    from src.utils.stop_cause import run_main

    # a Grok outage or no credits stops the run with its own exit code (task 1.2e): the ECS
    # wrapper defers the book and it resumes when Grok is back
    exit(run_main(main))
