"""Shared pytest fixtures for testing."""

import os

# The import step's title-page metadata request (src/ingestion/book_metadata) is ON in production;
# in tests it is OFF unless a test turns it on and injects a fake client - no test may reach Grok
# (a developer's .env key would otherwise make real, billed calls).
os.environ.setdefault("BOOK_METADATA", "0")
# Wikimedia pacing (src/utils/wikimedia_client._pace) would sleep 1 s per mocked request
os.environ.setdefault("WIKIMEDIA_MIN_INTERVAL_SECONDS", "0")
# Phase 2's place/unit Grokipedia + Wikipedia lookups (batch_parallel._enrich_in_place) reach the
# network: off unless a test turns them on and mocks them
os.environ.setdefault("PHASE2_REFERENCE_LOOKUPS", "0")
# Phase-0 translation is ON by default (production); tests that exercise it set it themselves
os.environ.setdefault("PHASE0_TRANSLATE", "0")
# Open Library book data (src/enrichment/book_editions) reaches the network: off unless a test turns
# it on and mocks it
os.environ.setdefault("OPEN_LIBRARY_LOOKUPS", "0")
# small batches are answered live in production (batch.min_requests); tests batch everything
os.environ.setdefault("BATCH_MIN_REQUESTS", "0")

import json
from pathlib import Path
from typing import Any, Dict
from unittest.mock import Mock

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    """Under pytest-xdist each worker writes its own log file (logs/test-gw0.log, ...): with the
    one ``log_file`` from pyproject.toml every worker would write the same file and their lines
    would overwrite and interleave. Runs before the logging plugin opens the file."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    log_file = config.getoption("log_file", None) or config.getini("log_file")
    if worker and log_file:
        path = Path(log_file)
        config.option.log_file = str(
            path.with_name(f"{path.stem}-{worker}{path.suffix}")
        )


@pytest.fixture
def mock_grok_client():
    """Mock GrokClient for testing without API calls."""
    client = Mock()
    client.extract_structured = Mock()
    client.extract_json = Mock()
    client.chat_completion = Mock()
    return client


@pytest.fixture
def sample_person_data() -> Dict[str, Any]:
    """Sample person data for testing."""
    return {
        "PersonID": "01H8XYZI1AB123CD456EF789GH",
        "name": "Dwight D. Eisenhower",
        "source_language": "English",
        "aliases": ["Ike"],
        "biographical_profile": {
            "birth_date": "1890-10-14",
            "nationality": "American",
            "role_type": "military_leader",
        },
        "event_mentions": [
            {
                "MentionID": "01H8XYZ...",
                "Event_Name": "D-Day",
                "EventID": "01H8XYZ...",
                "position_at_event": "Supreme Commander",
            }
        ],
    }


@pytest.fixture
def sample_parsed_chapter(tmp_path) -> Path:
    """Sample parsed chapter data as a file."""

    data = {
        "book": "Breakout and Pursuit",
        "chapter": 1,
        "chapter_title": "The Allies",
        "author": "Martin Blumenson",
        "series": "United States Army in World War II",
        "paragraphs": [
            {
                "paragraph_number": 1,
                "text": "General Eisenhower commanded the Allied forces.",
            }
        ],
    }

    event_data = {
        "Chapter": "The Allies",
        "Event": {
            "EventID": "01TEST123",
            "Sub-events": [
                {
                    "Sub-eventID": "01TESTSUB",
                    "Sub-event_summary": "Test event",
                    "Sub-event_fulltext": {
                        "1": "General Eisenhower commanded the Allied forces."
                    },
                }
            ],
        },
    }

    # Create parsed file
    parsed_file = tmp_path / "chapter1-parsed.json"
    with open(parsed_file, "w") as f:
        json.dump(data, f)

    # Create event file
    event_file = tmp_path / "chapter1-event.json"
    with open(event_file, "w") as f:
        json.dump(event_data, f)

    return event_file


@pytest.fixture
def temp_output_dir(tmp_path):
    """Temporary output directory for tests."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "people").mkdir()
    (output_dir / "places").mkdir()
    (output_dir / "events").mkdir()
    return output_dir


@pytest.fixture
def mock_config():
    """Mock configuration for testing."""
    return {
        "paths": {
            "output_root": "output",
            "cache_root": "cache",
        },
        "api": {
            "grok": {
                "max_retries": 3,
                "timeout": 60,
            }
        },
        "weather": {"enabled": True, "fetch_api_data": False},
        "maps": {"enabled": False},
        "external_maps": {"enabled": False},
    }


@pytest.fixture(autouse=True)
def _no_award_citations_by_default(monkeypatch):
    """Award-citation sourcing makes polite web calls; a developer's config may switch it on
    (enrichment.award_citations). Tests opt in explicitly."""
    monkeypatch.setenv("AWARD_CITATIONS_ENABLED", "false")


@pytest.fixture(autouse=True)
def _never_the_real_spend_counter(monkeypatch):
    """No test reserves against the REAL credit-gate counter (credit#spend in the cache table): a
    developer's config may turn gating on and their default AWS profile reaches the real table.
    A test that exercises the counter patches ``credit_gate._table`` itself (moto or a stub).
    """
    from src.utils import credit_gate

    def _blocked():
        raise RuntimeError(
            "a test reached the real credit-gate spend counter; patch credit_gate._table"
        )

    _blocked.real = getattr(credit_gate._table, "real", credit_gate._table)  # type: ignore[attr-defined]
    monkeypatch.setattr(credit_gate, "_table", _blocked)


@pytest.fixture(autouse=True)
def _billed_calls_never_read_the_local_config(monkeypatch):
    """A billed xAI call made without a GrokClient reads config.yaml for the credit gate
    (src/grok_client._gate_config). A developer's local config may turn gating on, and with AWS
    credentials a test would then reserve against the REAL spend counter: tests get the config
    they pass (gating off when they pass none). ``_gate_config.real`` is the unpatched one.
    """
    from src import grok_client

    real = getattr(grok_client._gate_config, "real", grok_client._gate_config)

    def _test_config(config):
        return config if config is not None else {}

    _test_config.real = real  # type: ignore[attr-defined]
    monkeypatch.setattr(grok_client, "_gate_config", _test_config)


@pytest.fixture(autouse=True)
def _fresh_corrupt_ledger():
    """Each test starts with no corrupt records from an earlier one (the ledger is per process:
    a corrupt index reported in one test would otherwise hold the next test's run)."""
    from src.utils import entity_records

    entity_records.reset_corrupt_records()
    yield
    entity_records.reset_corrupt_records()


@pytest.fixture(autouse=True)
def _fresh_found_before_memo():
    """openserp_enrichment remembers found-before answers per run (process): each test starts
    clean, so one test's queued page is not "queued" in the next."""
    from src.enrichment import openserp_enrichment

    openserp_enrichment.reset_known()
    yield
    openserp_enrichment.reset_known()


@pytest.fixture(autouse=True)
def _fresh_quarantine_alerts():
    """shared_record_upload alerts a quarantined copy once per process: each test starts clean."""
    from src.utils import shared_record_upload

    shared_record_upload._ALERTED.clear()
    yield
    shared_record_upload._ALERTED.clear()


@pytest.fixture(autouse=True)
def _fresh_outage_alerts():
    """The OpenSERP outage alerter and the AV move-failure window are per process: each test starts
    clean, so one test's first alert does not silence the next."""
    from src.enrichment import bibliography_resolver
    from src.ingestion import av_scan

    import sys

    from src.utils import phase3_heartbeat

    windows = [bibliography_resolver._OPENSERP_OUTAGE, av_scan._MOVE_ALERTS]
    # only when a test loaded it: importing the trigger Lambda builds boto3 clients (needs a region)
    trigger_handler = sys.modules.get("lambda_handlers.trigger_handler")
    if trigger_handler is not None:
        windows.append(trigger_handler._BUSY_NOTICES)
    for w in windows:
        w.reset()
    phase3_heartbeat.reset()
    yield
    for w in windows:
        w.reset()
    phase3_heartbeat.reset()


@pytest.fixture(autouse=True)
def _no_exit_report_of_unknown_finds(monkeypatch):
    """An UNKNOWN find state arms an interpreter-exit alert (find_queue._arm_exit_report); in the
    test process that would fire after pytest has closed its log streams. A test of the arming
    patches it back itself."""
    from src.utils import find_queue

    monkeypatch.setattr(find_queue, "_exit_report_armed", True)


@pytest.fixture(autouse=True)
def _fresh_alert_state():
    """Each test starts with no alert rate-limit / publish-failure state from an earlier one."""
    from src.utils import observe

    observe.reset_alert_state()


@pytest.fixture(autouse=True)
def _no_local_blocklists(monkeypatch):
    """Tests never read a blocklist index a developer built locally (cache/link-lists): the link
    check sees no list unless a test gives it one."""
    from src.utils import open_blocklists

    open_blocklists.reset()
    monkeypatch.setattr(open_blocklists, "_read_index", lambda: None)


@pytest.fixture(autouse=True)
def _no_document_lookups(request, monkeypatch):
    """A find's document lookup (D37-1) makes real requests and keeps its answer in the search
    cache: tests see no document unless they test the lookup (tests/test_document_link.py) or
    give one."""
    if request.module.__name__.endswith("test_document_link"):
        return
    from src.enrichment import document_link

    monkeypatch.setattr(document_link, "find", lambda *a, **k: None)


@pytest.fixture
def untraced():
    """A timing test measures the code, not coverage's tracer: on Python 3.12 coverage traces every
    line with sys.settrace (190x slower on html2text: 0.26 s -> 48 s), so tracing is paused while
    the test runs and restored after. Lines run here are not counted as covered; threads the test
    starts stay traced; a debugger's breakpoints in the test do not fire. With COVERAGE_CORE=sysmon
    (sys.monitoring, not settrace) this is a no-op: keep the timing budget, do not raise it.
    """
    import sys

    before = sys.gettrace()  # this thread's tracer (the test runs on it)
    sys.settrace(None)
    try:
        yield
    finally:
        sys.settrace(before)


@pytest.fixture(autouse=True)
def _local_run_is_not_aws_mode(request, monkeypatch):
    """No test runs in "AWS mode" (``aws_clients.aws_mode``: ``aws.enabled``, a Lambda or an ECS
    task) unless it sets the marker itself: the Lambda/ECS markers are removed. CACHE_TABLE only
    NAMES the table (it no longer switches modes), so it is left alone."""
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.delenv("ECS_CONTAINER_METADATA_URI_V4", raising=False)
    monkeypatch.delenv("ECS_CONTAINER_METADATA_URI", raising=False)


@pytest.fixture
def no_cache_table(monkeypatch):
    """A local run: no CACHE_TABLE. Several Lambda-handler test modules set it in os.environ at
    import, and src/utils/backends.create_cache_backend picks DynamoDB whenever it is set (as a
    Lambda must). Tests of a local GrokClient(<path>) use this (pytestmark usefixtures).
    """
    monkeypatch.delenv("CACHE_TABLE", raising=False)


@pytest.fixture(autouse=True)
def _no_leftover_grok_stop(monkeypatch):
    """A run-stopping Grok/service condition (src/utils/grok_models.stop_run) is process-global:
    one test's stop must not make later tests' Grok calls raise (task 1.2e/1.2f)."""
    from src.utils import grok_models

    monkeypatch.setattr(grok_models, "_stopped", {})


@pytest.fixture(autouse=True)
def _no_leftover_phase(monkeypatch):
    """PIPELINE_PHASE decides how strictly a batch answer is paired with its request (Phase 3:
    only by the id the batch returned). The entrypoint sets it in os.environ: one test's phase
    must not decide how the next test's batch is read."""
    monkeypatch.delenv("PIPELINE_PHASE", raising=False)


@pytest.fixture(autouse=True)
def _no_leftover_book(monkeypatch):
    """The batch-retrieve path sets BOOK_NAME in os.environ (ecs_entrypoint, a real task does):
    one test's book must not leak into the next test's log lines (2026-12-13: book=BookA broke
    test_a_slow_failing_emergency_sync_is_not_retried under xdist). Restored to the value the
    test started with, so module-level defaults still hold."""
    value = os.environ.get("BOOK_NAME")
    if value is None:
        monkeypatch.delenv("BOOK_NAME", raising=False)
    else:
        monkeypatch.setenv("BOOK_NAME", value)


@pytest.fixture(autouse=True)
def _no_live_xai_balance(monkeypatch):
    """src/grok_client loads .env, which may hold the real xAI management key: no test may read
    the live credit balance (task 1.1c). Tests that need a balance pass keys and a fake session.
    """
    from src.utils import grok_balance

    monkeypatch.delenv(grok_balance.MANAGEMENT_KEY_ENV, raising=False)
    monkeypatch.setattr(grok_balance, "_team", {})
    monkeypatch.setattr(grok_balance, "_management_key", {})


@pytest.fixture(autouse=True)
def _fresh_service_state(monkeypatch):
    """Outage streaks (src/utils/service_outage) and the wrapper's cached S3 client are
    process-global: one test's failures or patched boto3 must not leak into the next."""
    import sys

    from src.utils import service_outage

    service_outage.reset()
    ee = sys.modules.get("ecs_entrypoint")
    if ee is not None and hasattr(ee, "_s3"):
        monkeypatch.setattr(ee, "_s3", {})
    if ee is not None and hasattr(ee, "_synced_at"):
        # what this "task" synced: a record removed later is deleted from S3 (task 1.5)
        monkeypatch.setattr(ee, "_synced_at", {})
        monkeypatch.setattr(ee, "_synced_etag", {})
    if ee is not None and hasattr(ee, "_attempt_of"):
        monkeypatch.setattr(ee, "_attempt_of", {})  # this task's Phase 3 attempt number
        monkeypatch.setattr(ee, "_phase_failed", False)
    yield
    service_outage.reset()


@pytest.fixture(autouse=True)
def _fresh_link_policy():
    """src/utils/link_policy keeps the process's trusted-source list: re-read per test."""
    from src.utils import link_policy

    link_policy.reset()
    yield
    link_policy.reset()


@pytest.fixture(autouse=True)
def _private_search_cache(monkeypatch, tmp_path_factory):
    """src/utils/search_cache is the shared answer cache (DynamoDB in AWS): every test gets its
    own empty local one, so no test reads or writes the real table or another test's answers.
    """
    from src.utils import search_cache

    monkeypatch.setitem(
        search_cache._backend,
        "b",
        search_cache._LocalBackend(tmp_path_factory.mktemp("search_cache")),
    )


@pytest.fixture(autouse=True)
def _fresh_wikimedia_backoff():
    """src/utils/wikimedia_client remembers a host's 429 back-off for the process: a test that
    reached the real Wikimedia (integration) must not make a later test see 'backing off'.
    """
    from src.utils import wikimedia_client

    wikimedia_client.reset_state()
    yield
    wikimedia_client.reset_state()


@pytest.fixture(autouse=True)
def _private_fetch_events(monkeypatch, tmp_path_factory):
    """fetch_provenance writes review-queue events to ``output/_fetch_events`` when AWS is off: every
    test gets its own empty directory, so no test writes into the repo or sees another's finds, and
    the in-process id cache starts empty."""
    from src.utils import fetch_provenance as fp

    monkeypatch.setattr(fp, "_LOCAL_DIR", tmp_path_factory.mktemp("fetch_events"))
    monkeypatch.setattr(fp, "_LOCAL_SEEN", {})


@pytest.fixture(autouse=True)
def _private_corpus_links(monkeypatch, tmp_path_factory):
    """The corpus citation index (src/extraction/corpus_links) goes to a private local directory
    per test (find_pages' bucket is off in tests), never the repo's output/."""
    from src.extraction import corpus_links

    monkeypatch.setattr(
        corpus_links, "_LOCAL_DIR", tmp_path_factory.mktemp("corpus_links")
    )


@pytest.fixture(autouse=True)
def _no_link_safety(monkeypatch):
    """src/utils/link_safety asks Google Safe Browsing about URLs: off in every test (never a live
    request, even with a real key in the environment), and its breaker reset. Its own tests turn
    it on against a fake API."""
    from src.utils import link_safety

    monkeypatch.delenv(link_safety.KEY_ENV, raising=False)
    monkeypatch.setattr(link_safety, "_config", lambda: {"enabled": False})
    monkeypatch.setitem(link_safety._breaker, "until", 0.0)


@pytest.fixture
def queued_finds():
    """A reader of the review-queue events this test queued (fetch_provenance local store)."""

    from src.utils import fetch_provenance as fp

    def read(provider="openserp-find"):
        path = fp._LOCAL_DIR / f"{provider}.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]

    return read


@pytest.fixture(autouse=True)
def _private_id_aliases(monkeypatch, tmp_path_factory):
    """Merge pointers (src/utils/id_aliases) go to a private local file per test, never the repo's
    output/ or a real table."""
    from src.utils import id_aliases

    monkeypatch.setattr(
        id_aliases, "_LOCAL_FILE", tmp_path_factory.mktemp("id_aliases") / "a.jsonl"
    )
    id_aliases.reset_local()


@pytest.fixture(autouse=True)
def _private_find_pages(monkeypatch, tmp_path_factory):
    """Kept find pages (src/utils/find_pages) go to a private local directory per test, never the
    repo's output/ or a real bucket."""
    from src.utils import find_pages

    monkeypatch.setattr(find_pages, "_LOCAL_DIR", tmp_path_factory.mktemp("find_pages"))
    monkeypatch.setattr(
        find_pages, "_PHOTO_LOCAL_DIR", tmp_path_factory.mktemp("photos")
    )
    monkeypatch.setattr(find_pages, "_bucket", lambda: "")
    monkeypatch.setattr(find_pages, "_STORES", {})
    from src.utils import photo_records

    monkeypatch.setattr(
        photo_records, "_LOCAL_DIR", tmp_path_factory.mktemp("photo_records")
    )
    from src.utils import photo_pending

    monkeypatch.setattr(
        photo_pending, "_LOCAL_DIR", tmp_path_factory.mktemp("photo_pending")
    )


@pytest.fixture(autouse=True)
def _fresh_nara_lookups():
    """bibliography_finds remembers NARA catalog replies for the process (batch rounds): each test
    starts with none."""
    from src.enrichment import bibliography_finds

    bibliography_finds._LOOKED_UP.clear()
    bibliography_finds._VISION.clear()
    yield
    bibliography_finds._LOOKED_UP.clear()
    bibliography_finds._VISION.clear()


@pytest.fixture(autouse=True)
def _no_noted_manifest_moves():
    """Merges note (old file, survivor) for the book manifests (D26-3); no test inherits another's."""
    from src.utils import book_manifest

    book_manifest.discard_moves()
    yield
    book_manifest.discard_moves()


@pytest.fixture(autouse=True)
def _fresh_entrypoint_lock_state(monkeypatch):
    """ecs_entrypoint keeps the task's lock state in module globals (the SIGTERM flags, the lost /
    released locks, their tokens, whether this task holds its lock). A test that sets one and
    exits without clearing it changes how the next test's ``_remove_lock`` decides; which test runs
    next depends on the order (pytest-xdist splits files across workers). Each test starts as a
    fresh task. Only when a test has imported the entrypoint: importing it here would load it
    into every test."""
    import sys

    ee = sys.modules.get("ecs_entrypoint")
    if ee is None:
        yield
        return

    def _clear():
        ee._sigterm_running.clear()
        ee._sync_still_running.clear()
        ee._lock_lost_alerted.clear()
        ee._released_locks.clear()
        ee._lock_token.clear()

    _clear()
    monkeypatch.setattr(ee, "_lock_owned", True)
    yield
    _clear()


@pytest.fixture(autouse=True)
def _no_rediscovered_openserp_address():
    """openserp_client remembers a rediscovered OpenSERP address for the process: no test starts
    with another test's address."""
    from src.utils import openserp_client

    openserp_client._live.clear()
    yield
    openserp_client._live.clear()


@pytest.fixture
def no_rename_check(monkeypatch):
    """The trigger's slug-rename check fails CLOSED when it cannot read the upload (a missing or
    unreadable object is not processed). Tests of other submit logic use keys with no object, so
    they turn the check off with this fixture (list it AFTER any moto fixture: the trigger module
    builds its clients at import)."""
    import lambda_handlers.trigger_handler as th

    monkeypatch.setattr(th, "_source_renamed", lambda key, slug: False)


@pytest.fixture(autouse=True)
def _fresh_first_error(monkeypatch):
    """Each test starts with no "first error of this process" from an earlier one (it is kept per
    process for the failure alert), and no FIRST_ERROR_PATH sidecar."""
    from src.utils import observe

    monkeypatch.delenv(observe.FIRST_ERROR_ENV, raising=False)
    observe.reset_first_error()
    yield
    observe.reset_first_error()
