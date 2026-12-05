"""Centralized result dedup: URL-identity upsert, corroboration, never-downgrade, history."""

from src.utils.result_dedup import dedup_entity


def test_same_url_collapses_and_adds_history():
    data = {
        "images": [
            {"url": "https://ex.com/p.jpg", "title": "a"},
            {
                "url": "https://ex.com/p.jpg?utm_source=x",
                "title": "a",
            },  # tracking variant = same
        ]
    }
    dedup_entity(data, "people")
    assert len(data["images"]) == 1
    assert data["images"][0]["history"]  # observation recorded
    assert data["images"][0]["checked_at"]


def test_different_urls_preserved_corroboration():
    data = {
        "web_results": [
            {"url": "https://a.com/churchill", "claim": "initiated Dunkirk rescue"},
            {
                "url": "https://b.com/churchill",
                "claim": "initiated Dunkirk rescue",
            },  # 2nd source
        ]
    }
    dedup_entity(data, "people_groups")
    assert len(data["web_results"]) == 2  # corroboration kept


def test_never_downgrade_keeps_richer_stored():
    data = {
        "images": [
            {"url": "https://ex.com/x", "title": "detailed caption", "credit": "NARA"},
            {
                "url": "https://ex.com/x",
                "title": "",
            },  # thinner re-fetch -> must not overwrite
        ]
    }
    dedup_entity(data, "places")
    img = data["images"][0]
    assert img["title"] == "detailed caption" and img["credit"] == "NARA"


def test_upgrade_only_fills_absent():
    data = {
        "images": [
            {"url": "https://ex.com/x", "title": ""},
            {
                "url": "https://ex.com/x",
                "title": "now has a caption",
            },  # richer -> upgrade
        ]
    }
    dedup_entity(data, "places")
    assert data["images"][0]["title"] == "now has a caption"


def test_idempotent():
    data = {"images": [{"url": "https://ex.com/x", "title": "a"}]}
    dedup_entity(data, "places")
    n1 = len(data["images"])
    dedup_entity(data, "places")
    assert len(data["images"]) == n1  # re-running never grows


def test_resource_urls_string_list_dedup():
    data = {
        "resource_urls": [
            "https://archive.org/x",
            "https://archive.org/x?utm_medium=email",  # tracking variant = same
            "https://archive.org/y",
        ]
    }
    dedup_entity(data, "bibliography")
    assert len(data["resource_urls"]) == 2


def test_unknown_entity_noop():
    data = {"images": [{"url": "https://ex.com/x"}, {"url": "https://ex.com/x"}]}
    dedup_entity(data, "weather")  # no DEDUP_FIELDS -> untouched
    assert len(data["images"]) == 2


def test_bibliography_write_not_blocked_by_dedup(monkeypatch):
    """B1 regression: dedup must NOT stamp recheck fields onto strict-schema item types
    (mentions = additionalProperties:false). A bibliography record WITH mentions +
    duplicate resource_urls must still PASS the central write guard after dedup."""
    import os

    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    from pathlib import Path
    from src.utils.file_lock import _validate_entity

    rec = {
        "BibliographyID": "01HQ3M8R9V2X7YABCDEFGH0JKM",
        "title": "Siegfried Line Campaign",
        "resource_urls": ["https://archive.org/x", "https://archive.org/x"],  # dup
        "mentions": [
            {
                "MentionID": "01HQ3M8R9V2X7YABCDEFGH0JKN",
                "book": "A",
                "verbatim_reference": "FUSA G-2 file",
            }
        ],
    }
    ok = _validate_entity(Path("output/bibliography/x.json"), rec, record_stats=False)
    assert ok is True  # write NOT blocked
    assert len(rec["resource_urls"]) == 1  # resource_urls deduped
    assert (
        "checked_at" not in rec["mentions"][0]
    )  # mentions NOT stamped (strict schema)


def test_people_academic_references_deduped(monkeypatch):
    data = {
        "academic_references": [
            {"url": "https://a.edu/x", "title": "t"},
            {"url": "https://a.edu/x?utm_source=y", "title": "t"},  # same
        ]
    }
    dedup_entity(data, "people")
    assert len(data["academic_references"]) == 1


def test_repeat_dedup_is_byte_identical(monkeypatch):
    import copy
    import json

    data = {"images": [{"url": "https://ex.com/p.jpg", "checked_at": "2020-01-01"}]}
    dedup_entity(data, "people")
    first = copy.deepcopy(data)
    assert first["images"][0]["checked_at"] == "2020-01-01"  # no false "verified today"
    assert first["images"][0]["history"] == [{"checked_at": "2020-01-01"}]
    dedup_entity(data, "people")
    assert json.dumps(data, sort_keys=True) == json.dumps(first, sort_keys=True)


def test_stray_observed_now_is_stripped_and_never_forges_a_stamp():
    data = {
        "images": [
            {
                "url": "https://ex.com/p.jpg",
                "checked_at": "2020-01-01",
                "history": [{"checked_at": "2020-01-01"}],
                "_observed_now": True,
            }
        ]
    }
    dedup_entity(data, "people")
    e = data["images"][0]
    assert "_observed_now" not in e
    assert e["checked_at"] == "2020-01-01" and len(e["history"]) == 1


def test_stray_marker_stripped_on_fail_safe_path(monkeypatch):
    import src.utils.result_dedup as rd

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(rd, "_dedup_list", boom)
    data = {"images": [{"url": "https://ex.com/p.jpg", "_observed_now": True}]}
    dedup_entity(data, "people")
    assert data["images"] == [{"url": "https://ex.com/p.jpg"}]


def test_future_or_malformed_checked_at_becomes_today():
    import src.utils.result_dedup as rd

    for bad in ("2999-01-01", "20200101", "2020-13-45", 5, "yesterday"):
        data = {"images": [{"url": "https://ex.com/p.jpg", "checked_at": bad}]}
        dedup_entity(data, "people")
        e = data["images"][0]
        assert e["checked_at"] == rd.utc_today_iso()
        assert e["history"] == [{"checked_at": rd.utc_today_iso()}]


def test_malformed_history_rows_dropped_with_counted_warning(monkeypatch):
    import src.utils.result_dedup as rd

    warns = []
    monkeypatch.setattr(
        rd, "observe_warn_counted", lambda scope, event, **kw: warns.append(event)
    )
    data = {
        "images": [
            {
                "url": "https://ex.com/p.jpg",
                "checked_at": "2020-01-01",
                "history": [
                    {"checked_at": "2020-01-01"},
                    {"checked_at": "2999-01-01"},
                    {"checked_at": "junk"},
                    "str",
                ],
            }
        ]
    }
    dedup_entity(data, "people")
    assert data["images"][0]["history"] == [{"checked_at": "2020-01-01"}]
    assert warns == ["history_row_dropped"]


def test_all_history_rows_malformed_restamps_first_row():
    import src.utils.result_dedup as rd

    data = {
        "images": [
            {
                "url": "https://ex.com/p.jpg",
                "checked_at": "2020-01-01",
                "history": ["x"],
            }
        ]
    }
    dedup_entity(data, "people")
    assert data["images"][0]["history"] == [{"checked_at": "2020-01-01"}]
    assert rd.utc_today_iso() >= "2020-01-01"


def test_duplicate_merge_adds_at_most_one_row_per_day():
    url = "https://ex.com/p.jpg"
    data = {"images": [{"url": url}, {"url": url}, {"url": url + "?utm_source=x"}]}
    dedup_entity(data, "people")
    assert len(data["images"]) == 1
    assert len(data["images"][0]["history"]) == 1
