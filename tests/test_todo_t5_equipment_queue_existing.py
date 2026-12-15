"""TODO 5367: ``equipment_images._queue_existing`` queues the images attached before the vision step
(Phase 2 legacy, OpenSERP) for vision instead of trusting them.

The TODO's remaining part (resolve an OpenSERP PAGE url to its image before queueing) is not built:
this file pins what the function does today, so that change shows up here.
"""

from src.enrichment import equipment_images as ei


def test_a_never_checked_image_is_queued_pending_and_not_trusted():
    rec = {"images": [{"url": "https://x/a.jpg", "source": "openserp"}]}
    ei._queue_existing(rec)
    img = rec["images"][0]
    assert img["vision_check"] == ei.PENDING
    assert img["vision_verified"] is False
    assert img["vision_attempts"] == 0
    assert img["candidate_source"] == "openserp"


def test_a_legacy_verified_flag_without_a_recorded_check_is_not_believed():
    rec = {"images": [{"url": "https://x/a.jpg", "vision_verified": True}]}
    ei._queue_existing(rec)
    assert rec["images"][0]["vision_check"] == ei.PENDING
    assert rec["images"][0]["vision_verified"] is False
    assert rec["images"][0]["candidate_source"] == "unknown"


def test_a_recorded_check_keeps_the_image_verified():
    rec = {
        "images": [
            {
                "url": "https://x/a.jpg",
                "vision_verified": True,
                "vision_checked_at": "2026-12-01T00:00:00+00:00",
            }
        ]
    }
    ei._queue_existing(rec)
    assert rec["images"][0]["vision_check"] == ei.VERIFIED
    assert rec["images"][0]["vision_verified"] is True


def test_an_image_with_a_verdict_is_left_alone():
    done = {"url": "https://x/r.jpg", "vision_check": ei.REJECTED, "vision_attempts": 3}
    rec = {"images": [dict(done)]}
    ei._queue_existing(rec)
    assert rec["images"][0] == done


def test_an_openserp_title_becomes_the_caption_but_never_replaces_one():
    rec = {
        "images": [
            {"url": "https://x/a.jpg", "title": "M4 Sherman"},
            {"url": "https://x/b.jpg", "title": "T", "caption": "kept"},
        ]
    }
    ei._queue_existing(rec)
    assert rec["images"][0]["caption"] == "M4 Sherman"
    assert rec["images"][1]["caption"] == "kept"


def test_the_legacy_loose_media_copy_is_dropped_and_odd_entries_survive():
    rec = {
        "images": ["junk", None, {"url": "https://x/a.jpg"}],
        "media": [{"url": "u"}],
    }
    ei._queue_existing(rec)
    assert "media" not in rec
    assert rec["images"][:2] == ["junk", None]
    assert rec["images"][2]["vision_check"] == ei.PENDING


def test_a_record_with_no_images_is_unchanged_but_for_the_media_copy():
    rec = {"common_name": "x"}
    ei._queue_existing(rec)
    assert rec == {"common_name": "x"}


def test_it_is_idempotent():
    rec = {"images": [{"url": "https://x/a.jpg"}]}
    ei._queue_existing(rec)
    first = {**rec["images"][0]}
    ei._queue_existing(rec)
    assert rec["images"][0] == first
