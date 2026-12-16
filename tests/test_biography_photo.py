"""A person's Wikipedia lead image (owner finding B): taken with its stated licence, vetted by the
portrait check, stored like a web photo, recorded with full provenance - and the old person_photos/
store is gone."""

import io

import pytest

import src.extraction.enrich_biographies as eb
from src.enrichment import portrait_check as pc
from src.extraction import biography_photo as bp
from src.extraction import biography_sources as bs
from src.grok_client import BatchModeCollecting
from src.utils import photo_records
from src.utils.wikimedia_client import TRANSIENT

PID = "01HPRSN0000000000000000001"
IMG = "https://upload.wikimedia.org/wikipedia/commons/a/ab/Omar_Bradley.jpg"
PAGE = "https://en.wikipedia.org/w/index.php?title=Omar_Bradley&oldid=1"


def _png():
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (120, 90, 60)).save(buf, "PNG")
    return buf.getvalue()


class _Grok:
    def __init__(self, verdict="YES"):
        self.verdict, self.calls = verdict, 0

    def extract_json_with_image_base64(self, **kw):
        self.calls += 1
        return {"verdict": self.verdict, "reason": "an officer"}

    def vision_base64_request_id(self, *a, **k):
        return "abcdef0123456789"

    def _get_model(self, kind):
        return "grok-test"


def _person(with_page=True):
    bio = {}
    if with_page:
        bio["biography_sources"] = [
            {"source": "Wikipedia", "page": PAGE, "page_title": "Omar Bradley"}
        ]
    return {
        "PersonID": PID,
        "name": "Omar Bradley",
        "biographical_profile": bio,
        "images": [],
    }


@pytest.fixture
def wiki(monkeypatch):
    state = {
        "api": {
            "query": {
                "pages": {
                    "1": {"original": {"source": IMG}, "pageimage": "Omar_Bradley.jpg"}
                }
            }
        },
        "licence": "CC BY-SA 4.0",
        "bytes": _png(),
    }
    monkeypatch.setattr(
        "src.utils.wikimedia_client.wikimedia_json_or_transient",
        lambda *a, **k: state["api"],
    )
    monkeypatch.setattr(eb, "_fetch_image_license", lambda fn: state["licence"])
    monkeypatch.setattr(pc, "fetch_image", lambda url: state["bytes"])
    return state


def _run(person, grok, due=(bs.PHOTO,)):
    return bp.photo_step(
        "Omar Bradley", person, person["biographical_profile"], grok, list(due)
    )


def test_the_lead_image_is_stored_with_its_licence_and_a_record(wiki):
    person, grok = _person(), _Grok()
    assert _run(person, grok) is True
    (img,) = person["images"]
    assert img["url"] == IMG and img["source"] == img["candidate_source"] == "wikipedia"
    assert img["source_page_url"] == PAGE
    assert img["vision_check"] == "verified" and img["vision_verified"] is True
    assert img["licence_evidence"] == {
        "basis": "wikimedia",
        "source_domain": "en.wikipedia.org",
        "licence_text": "CC BY-SA 4.0",
    }
    assert (
        img["copyright_status"] == "CC BY-SA 4.0"
    )  # the stated licence, not the assumption
    assert img["local_path"].startswith("output/photos/files/")
    assert not img.get("needs_review")
    rec = photo_records.read_record(img["sha256"])
    assert rec is not None
    assert rec["depicts"][0]["PersonID"] == PID and rec["PhotoID"] == img["PhotoID"]
    lookup = person["biographical_profile"]["biography_lookups"][bs.PHOTO]
    assert lookup["result"] == bs.FOUND and lookup["page"] == PAGE
    assert grok.calls == 1


def test_an_unconfirmed_image_is_kept_flagged_and_a_no_is_thrown_away(wiki):
    person = _person()
    assert _run(person, _Grok("UNKNOWN"))
    assert person["images"][0]["needs_review"] is True
    assert person["images"][0]["vision_check"] == "pending"
    rejected = _person()
    assert _run(rejected, _Grok("NO")) is False
    assert rejected["images"] == []
    assert (
        rejected["biographical_profile"]["biography_lookups"][bs.PHOTO]["result"]
        == bs.NOT_FOUND
    )


def test_an_article_without_an_image_is_not_found(wiki):
    wiki["api"] = {"query": {"pages": {"1": {"title": "Omar Bradley"}}}}
    person = _person()
    assert _run(person, _Grok()) is False
    assert (
        person["biographical_profile"]["biography_lookups"][bs.PHOTO]["result"]
        == bs.NOT_FOUND
    )


def test_an_outage_or_unresolved_licence_or_failed_fetch_is_failed_and_retried(
    wiki, monkeypatch
):
    person = _person()
    wiki["licence"] = None  # Commons gave no answer: never stored as "unknown"
    assert _run(person, _Grok()) is False
    assert (
        person["biographical_profile"]["biography_lookups"][bs.PHOTO]["result"]
        == bs.FAILED
    )
    wiki["licence"] = "PD"
    wiki["bytes"] = None
    assert _run(person, _Grok()) is False
    assert (
        person["biographical_profile"]["biography_lookups"][bs.PHOTO]["result"]
        == bs.FAILED
    )
    monkeypatch.setattr(
        "src.utils.wikimedia_client.wikimedia_json_or_transient",
        lambda *a, **k: TRANSIENT,
    )
    assert _run(person, _Grok()) is False
    assert bs.PHOTO in bs.sources_to_ask({**person, "enrichment_status": "enriched"})


def test_a_queued_check_is_collected_not_recorded(wiki):
    class _Queued(_Grok):
        def extract_json_with_image_base64(self, **kw):
            raise BatchModeCollecting()

    person = _person()
    with pytest.raises(BatchModeCollecting):
        _run(person, _Queued())
    assert "biography_lookups" not in person["biographical_profile"]


def test_the_same_bytes_already_on_the_record_are_not_added_twice(wiki):
    person = _person()
    assert _run(person, _Grok())
    person["biographical_profile"].pop("biography_lookups")
    person["images"][0][
        "url"
    ] = "https://elsewhere.org/same.png"  # same bytes, another URL
    assert _run(person, _Grok()) is False
    assert len(person["images"]) == 1
    assert (
        person["biographical_profile"]["biography_lookups"][bs.PHOTO]["result"]
        == bs.FOUND
    )


def test_the_photo_source_is_due_only_once_the_article_answered():
    assert bs.PHOTO not in bs.sources_to_ask(_person(with_page=False))
    assert bs.PHOTO in bs.sources_to_ask(_person())
    done = _person()
    bs.record_lookup(
        done["biographical_profile"], bs.PHOTO, bs.FOUND, PAGE, "2026-12-16"
    )
    assert bs.PHOTO not in bs.sources_to_ask(done)


def test_it_is_asked_in_the_same_pass_the_article_answered(wiki):
    person = _person()
    assert (
        _run(person, _Grok(), due=()) is True
    )  # not in `due` (computed before the article)


def test_the_retired_person_photos_store_is_not_written_any_more():
    for name in (
        "_preserve_person_photo",
        "_store_wikipedia_image",
        "get_wikipedia_image",
    ):
        assert not hasattr(eb, name)


# --- without a vision client nothing else opens the image: Pillow's header and the pixel cap -------


def test_without_a_client_a_decompression_bomb_is_never_stored(wiki, monkeypatch):
    from PIL import Image

    from src.utils import find_pages

    buf = io.BytesIO()
    Image.new("1", (9000, 9000)).save(buf, "PNG")  # 81 MP, tiny file
    wiki["bytes"] = buf.getvalue()
    kept = []
    monkeypatch.setattr(find_pages, "keep_photo", lambda body, ext: kept.append(1))
    person = _person()
    assert _run(person, None) is False
    assert kept == [] and person["images"] == []


def test_without_a_client_bytes_that_are_not_an_image_are_never_stored(
    wiki, monkeypatch
):
    from src.utils import find_pages

    wiki["bytes"] = b"<html>not an image</html>"
    kept = []
    monkeypatch.setattr(find_pages, "keep_photo", lambda body, ext: kept.append(1))
    person = _person()
    assert _run(person, None) is False and kept == []


def test_without_a_client_a_normal_image_is_still_kept_unverified(wiki):
    person = _person()
    assert _run(person, None) is True
    (img,) = person["images"]
    assert img["needs_review"] is True and img["vision_check"] == "pending"


def test_a_given_name_before_a_particle_never_names_the_person_alone():
    from src.enrichment.web_photos import _name_words

    assert "gerd" not in _name_words("gerd von rundstedt")
    assert "rundstedt" in _name_words("gerd von rundstedt")
    assert "charles" not in _name_words("charles de gaulle")
    assert "gaulle" in _name_words("charles de gaulle")
    # "Montgomery" is not a given name: "Montgomery of Alamein" is still named by it
    assert "montgomery" in _name_words("montgomery of alamein")
