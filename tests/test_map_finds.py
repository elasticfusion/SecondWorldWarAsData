"""D17 (owner): who checks a map URL before it becomes a map record. Human-submitted and Wikipedia
maps are trusted; an OpenSERP find is Grok-validated, then human-validated; a Grok find is re-checked
by Grok as a separate job, then human-evaluated."""

import json
from pathlib import Path

import pytest

from src.extraction import map_finds as mf
from src.extraction import openserp_maps as om
from src.utils import fetch_provenance as fp
from src.utils import find_queue

PLACE = {"PlaceID": "01HX7YZABCDEFGHJKMNPQRSTVW", "current_name": "Aachen"}
WEB = "https://www.loc.gov/item/aachen-1944/"
WIKI = "https://commons.wikimedia.org/wiki/File:Aachen_1944.jpg"
IMG = "https://www.loc.gov/aachen.jpg"


@pytest.mark.parametrize(
    "url,trusted",
    [
        ("https://en.wikipedia.org/wiki/Battle_of_Aachen", True),
        ("https://upload.wikimedia.org/x.jpg", True),
        ("https://wikipedia.org/wiki/x", True),
        ("http://en.wikipedia.org/wiki/x", False),  # not https
        ("https://evilwikipedia.org/x", False),
        ("https://wikipedia.org.evil.com/x", False),
        (WEB, False),
        ("not a url", False),
    ],
)
def test_only_wikipedia_and_wikimedia_are_trusted_by_default(url, trusted):
    assert mf.is_trusted_host(url, mf.trusted_hosts({})) is trusted


def test_the_trusted_hosts_are_configurable_and_checked(caplog):
    assert mf.trusted_hosts({"trusted_hosts": ["LOC.gov "]}) == ("loc.gov",)
    with caplog.at_level("WARNING"):
        assert mf.trusted_hosts({"trusted_hosts": ["org", ".gov", "", "loc.gov"]}) == (
            "loc.gov",
        )
    assert "trusted_host_ignored" in caplog.text
    assert not mf.is_trusted_host(
        "https://en.wikipedia.org:8443/x", mf.DEFAULT_TRUSTED_HOSTS
    )
    assert not mf.is_trusted_host(
        "https://wikipedia.org@evil.com/x", mf.DEFAULT_TRUSTED_HOSTS
    )
    assert mf.is_trusted_host(WEB, mf.trusted_hosts({"trusted_hosts": ["loc.gov"]}))
    assert mf.trusted_hosts({"trusted_hosts": "loc.gov"}) == mf.DEFAULT_TRUSTED_HOSTS


# --- an OpenSERP find -------------------------------------------------------------------------


@pytest.fixture
def queue(monkeypatch):
    queued, recorded = [], set()

    def enqueue(**kw):
        queued.append(kw)
        recorded.add(kw["url"])
        return find_queue.ENQUEUED

    monkeypatch.setattr(find_queue, "enqueue_find", enqueue)
    monkeypatch.setattr(
        find_queue, "already_queued", lambda p, url, o, **k: url in recorded
    )
    return queued


@pytest.fixture(autouse=True)
def pinned(monkeypatch):
    """The image Grok approved, fetched to pin its checksum (no network in tests)."""
    monkeypatch.setattr(
        mf, "image_sha256", lambda url, data=None: "ab" * 32 if (url or data) else None
    )


@pytest.fixture
def grok_says_yes(monkeypatch):
    calls = []

    def verify(**kw):
        calls.append(kw["map_url"])
        return True, True, IMG, {"units": ["1st Infantry Division"]}, "req-1"

    monkeypatch.setattr(om, "_verify_map_relevance", verify)
    monkeypatch.setattr(om, "_download_map_image", lambda *a, **k: (False, None))
    return calls


def _openserp(url, tmp_path, seen=None):
    result = {"url": url, "title": "Aachen 1944", "engine": "bing"}
    return om._process_search_result(
        result, "Aachen", PLACE, "1944-10", "Battle of Aachen", object(), 10, 30,
        None, tmp_path, seen if seen is not None else set(),
    )  # fmt: skip


def test_an_openserp_find_goes_to_a_person_after_grok_approves_it(
    tmp_path, queue, grok_says_yes
):
    assert _openserp(WEB, tmp_path) == (False, 0)
    assert list(tmp_path.glob("*.json")) == []  # not a record yet
    (item,) = queue
    assert item["provider"] == mf.PROVIDER and item["url"] == WEB
    draft = item["params"]["map_draft"]
    assert draft["external_source_url"] == WEB and draft["depicted"]
    assert (
        draft["depicted_provenance"]["request_id"] == "req-1"
    )  # Grok's approving request
    assert (
        item["params"]["finder"] == mf.OPENSERP and item["params"]["image_url"] == IMG
    )


def test_a_queued_find_is_never_judged_by_grok_again(tmp_path, queue, grok_says_yes):
    _openserp(WEB, tmp_path)
    assert _openserp(WEB, tmp_path) == (False, 1)  # the next run
    assert grok_says_yes == [WEB] and len(queue) == 1


def test_a_find_grok_refuses_is_neither_queued_nor_imported(
    tmp_path, queue, monkeypatch
):
    monkeypatch.setattr(
        om, "_verify_map_relevance", lambda **k: (False, False, None, None, None)
    )
    assert _openserp(WEB, tmp_path) == (False, 0) and queue == []


def test_a_wikipedia_find_is_imported_once_grok_approves_it(
    tmp_path, queue, grok_says_yes, monkeypatch
):
    wiki_img = "https://upload.wikimedia.org/aachen.jpg"

    def verify(**k):
        grok_says_yes.append(k["map_url"])
        return True, True, wiki_img, {"units": ["x"]}, "r"

    monkeypatch.setattr(om, "_verify_map_relevance", verify)
    assert _openserp(WIKI, tmp_path) == (True, 0)
    (f,) = tmp_path.glob("*.json")
    rec = json.loads(f.read_text())
    assert rec["found_trust"] == {
        "basis": mf.TRUSTED_HOST,
        "finder": mf.OPENSERP,
        "review_event_id": None,
    }
    assert queue == [] and grok_says_yes == [
        WIKI
    ]  # Grok still checked it is the place's map


# --- a Grok find ------------------------------------------------------------------------------


def test_a_grok_find_is_rechecked_by_grok_vision_then_goes_to_a_person(
    tmp_path, queue, monkeypatch
):
    from src.extraction import grok_search_maps as gsm

    looks = []
    monkeypatch.setattr(gsm, "download_image", lambda url: looks.append(url) or b"img")
    monkeypatch.setattr(
        gsm, "verify_map_with_vision", lambda *a: (True, "a map of Aachen")
    )
    result = {"title": "Aachen", "url": WIKI, "image_url": IMG, "source": "Wikimedia"}
    args = (result, "Aachen", None, "ctx", None, None, None, None, tmp_path, tmp_path, object(), PLACE)  # fmt: skip
    assert gsm._process_search_result(*args) is True
    assert (
        list(tmp_path.glob("*.json")) == []
    )  # even on a trusted host: a person decides
    assert queue[0]["params"]["finder"] == mf.GROK
    assert gsm._process_search_result(*args) is False and looks == [
        IMG
    ]  # no second look


# --- a person's decision ----------------------------------------------------------------------


def _event(status, draft=None, url=WEB, eid="ev-1"):
    draft = draft or {
        "MapID": "01HX7YZABCDEFGHJKMNPQRSTVX",
        "map_title": "Aachen 1944",
        "external_source_url": url,
        "place_name": "Aachen",
    }
    return {
        "provider": mf.PROVIDER,
        "fetch_event_id": eid,
        "endpoint": url,
        "review_status": status,
        "request_params": {"finder": mf.OPENSERP, "image_url": IMG, "map_draft": draft},
    }


@pytest.fixture
def events(monkeypatch):
    from src.enrichment import fetch_review

    stored = {"events": [], "errors": 0}
    monkeypatch.setattr(
        fetch_review, "load_events", lambda: (stored["events"], stored["errors"])
    )
    return stored


def test_an_approved_find_becomes_its_record_once(tmp_path, events):
    events["events"] = [_event(fp.AFFIRMED)]
    assert mf.apply_approved(tmp_path, {}) == 1
    (f,) = tmp_path.glob("*.json")
    rec = json.loads(f.read_text())
    assert rec["found_trust"] == {
        "basis": mf.HUMAN_REVIEWED,
        "finder": mf.OPENSERP,
        "review_event_id": "ev-1",
    }
    assert mf.apply_approved(tmp_path, {}) == 0  # the next run: already its record


@pytest.mark.parametrize("status", [fp.PENDING, fp.REJECTED, None])
def test_a_find_nobody_approved_is_not_a_record(tmp_path, events, status):
    events["events"] = [_event(status)]
    assert mf.apply_approved(tmp_path, {}) == 0 and list(tmp_path.glob("*.json")) == []


@pytest.mark.parametrize(
    "draft",
    [
        {"MapID": "x", "external_source_url": WEB},
        {
            "MapID": "01HX7YZABCDEFGHJKMNPQRSTVX",
            "external_source_url": "https://other.org/",
        },
    ],
)
def test_an_approved_item_whose_record_is_not_its_own_is_said(
    tmp_path, events, draft, caplog
):
    events["events"] = [_event(fp.AFFIRMED, draft=draft)]
    with caplog.at_level("ERROR"):
        assert mf.apply_approved(tmp_path, {}) == 0
    assert "map_finds.draft_invalid" in caplog.text


def test_an_unreadable_queue_imports_nothing_and_is_said(tmp_path, events, caplog):
    events["events"], events["errors"] = [_event(fp.AFFIRMED)], 2
    with caplog.at_level("ERROR"):
        assert mf.apply_approved(tmp_path, {}) == 0
    assert "map_finds.queue_unreadable" in caplog.text


def test_an_approved_map_is_not_submitted_as_a_document(monkeypatch):
    from src.enrichment import fetch_review

    sent = []
    monkeypatch.setattr(
        fetch_review,
        "list_affirmed",
        lambda: [
            _event(fp.AFFIRMED),
            {"provider": "openserp-find", "fetch_event_id": "d"},
        ],
    )
    monkeypatch.setattr(fetch_review, "_s3_client_and_bucket", lambda: (object(), "b"))
    monkeypatch.setattr(
        fetch_review,
        "_submit_one_find",
        lambda find, *a: sent.append(find["fetch_event_id"]),
    )
    fetch_review.submit_affirmed_batch()
    assert sent == ["d"]


def test_a_curated_map_is_trusted_as_a_persons():
    from src.extraction.external_maps import create_map_record

    rec = create_map_record(
        {
            "title": "t",
            "external_source": "x",
            "external_source_url": WEB,
            "license": "PD",
        },
        (None, None, None, None),
        None,
        None,
        "filesystem",
    )
    assert rec["found_trust"]["basis"] == mf.HUMAN_SUBMITTED


def test_phase3_imports_approvals_before_it_searches():
    text = (
        Path(__file__).resolve().parent.parent / "phase3_enrich_data.py"
    ).read_text()
    assert text.index("map_finds.apply_approved") < text.index("import_openserp_maps(")


# --- review fixes -------------------------------------------------------------------------


def test_a_trusted_page_whose_image_is_elsewhere_goes_to_a_person(
    tmp_path, queue, monkeypatch
):
    monkeypatch.setattr(
        om,
        "_verify_map_relevance",
        lambda **k: (True, True, IMG, {"units": ["x"]}, "r"),
    )
    assert _openserp(WIKI, tmp_path) == (False, 0)
    assert list(tmp_path.glob("*.json")) == [] and queue[0]["url"] == WIKI


def test_nothing_is_spent_on_a_find_that_could_not_be_queued(
    tmp_path, queue, grok_says_yes
):
    no_id = {"current_name": "Aachen"}
    result = {"url": WEB, "title": "t", "engine": "bing"}
    args = (result, "Aachen", no_id, None, "c", object(), 10, 30, None, tmp_path, set())
    assert om._process_search_result(*args) == (False, 1)
    long_url = {"url": WEB + "x" * 600, "title": "t", "engine": "bing"}
    assert om._process_search_result(long_url, *args[1:]) == (False, 1)
    assert grok_says_yes == [] and queue == []


def test_a_find_with_no_image_to_pin_is_not_queued_and_said(
    tmp_path, queue, grok_says_yes, monkeypatch, caplog
):
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    monkeypatch.setattr(mf, "image_sha256", lambda url, data=None: None)
    with caplog.at_level("WARNING"):
        assert _openserp(WEB, tmp_path) == (False, 0) and queue == []
    assert "not_queued" in caplog.text


def test_a_find_that_could_not_be_stored_leaves_the_place_unsearched(
    tmp_path, monkeypatch
):
    from unittest import mock

    monkeypatch.setattr(find_queue, "already_queued", lambda *a, **k: False)
    monkeypatch.setattr(find_queue, "enqueue_find", lambda **kw: find_queue.FAILED)
    monkeypatch.setattr(
        om,
        "_verify_map_relevance",
        lambda **k: (True, True, IMG, {"units": ["x"]}, "r"),
    )
    monkeypatch.setattr(om, "search_with_openserp", lambda *a, **k: [
        {"url": WEB, "title": "t", "engine": "bing"}])  # fmt: skip
    place = tmp_path / "p.json"
    place.write_text(json.dumps(PLACE))
    history = mock.Mock()
    history.has_searched.return_value = False
    om._process_place_file(
        place, 1, 1, history, True, 5, "u", object(), 10, 30, None, tmp_path, set()
    )  # fmt: skip
    history.mark_searched.assert_not_called()  # searched again next run


def test_an_approved_map_is_not_rechecked_as_a_page():
    from src.enrichment import find_recheck

    assert not find_recheck._eligible(_event(fp.AFFIRMED))
    assert find_recheck._eligible({**_event(fp.AFFIRMED), "provider": "openserp-find"})


def test_the_draft_survives_the_review_items_cleanup(tmp_path, monkeypatch):
    draft = om._create_map_record(
        "01HX7YZABCDEFGHJKMNPQRSTVX", {"url": WEB, "title": "Aachen", "engine": "bing"},
        PLACE, "Aachen", "1944-10", None,
    )  # fmt: skip
    om._apply_depicted(
        draft, {"units": ["1st ID"], "places": ["Aachen"]}, object(), "r", IMG
    )
    assert find_queue._clean_value(draft) == draft


def test_a_reviewer_sees_the_image_place_and_what_it_shows(monkeypatch):
    import lambda_handlers.urlreview_ui_handler as ui

    event = _event(fp.PENDING)
    event["request_params"]["map_draft"].update(
        date="1944-10", depicted={"units": ["1st ID"]}
    )
    view = ui._map_view(event)["map"]
    assert (
        view["image_url"] == IMG
        and view["place"] == "Aachen"
        and view["shows"] == "1st ID"
    )
    event["request_params"]["image_url"] = "javascript:alert(1)"
    assert ui._map_view(event)["map"]["image_url"] == ""
    assert ui._map_view({"provider": "openserp-find"}) == {}


def test_approved_maps_are_not_counted_for_the_phase1_batch(monkeypatch):
    import lambda_handlers.urlreview_ui_handler as ui
    from src.enrichment import fetch_review

    monkeypatch.setattr(
        fetch_review,
        "list_affirmed",
        lambda: [_event(fp.AFFIRMED), {"provider": "openserp-find"}],
    )
    body = json.loads(ui._get_affirmed()["body"])
    assert body == {"count": 1, "maps": 1}


@pytest.fixture
def downloads(monkeypatch, tmp_path):
    store = tmp_path / "img"
    got = {"bytes": b"map"}

    def download(url, map_id, path, *a, **k):
        if got["bytes"] is None:
            return False, None
        f = Path(path) / f"{map_id}.jpg"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(got["bytes"])
        return True, str(f)

    monkeypatch.setattr(om, "_download_map_image", download)
    return store, got


def test_an_approved_map_is_imported_only_with_the_image_grok_approved(
    tmp_path, events, downloads
):
    import hashlib

    store, got = downloads
    out = tmp_path / "out"
    event = _event(fp.AFFIRMED)
    event["request_params"]["image_sha256"] = hashlib.sha256(b"map").hexdigest()
    event["request_params"]["map_draft"]["local_image_path"] = "/etc/passwd"  # forged
    events["events"] = [event]
    got["bytes"] = b"another image"
    assert mf.apply_approved(out, {"image_storage_path": str(store)}) == 0
    assert not list(store.glob("*.jpg"))  # the wrong image is not kept
    got["bytes"] = None
    assert (
        mf.apply_approved(out, {"image_storage_path": str(store)}) == 0
    )  # no image: next run
    got["bytes"] = b"map"
    assert mf.apply_approved(out, {"image_storage_path": str(store)}) == 1
    rec = json.loads(next(out.glob("*.json")).read_text())
    assert (
        rec["local_image_path"].startswith(str(store)) and rec["file_format"] == "jpg"
    )


def test_a_second_approved_item_of_the_same_map_is_said_not_written(
    tmp_path, events, caplog
):
    second = _event(fp.AFFIRMED, eid="ev-2")
    second["request_params"]["map_draft"] = {
        **second["request_params"]["map_draft"], "MapID": "01HX7YZABCDEFGHJKMNPQRSTVY"}  # fmt: skip
    events["events"] = [_event(fp.AFFIRMED), second]
    with caplog.at_level("INFO"):
        assert mf.apply_approved(tmp_path, {}) == 1
    assert "map_finds.already_a_record" in caplog.text
    assert "map_finds.apply status=ok approved=2 written=1" in caplog.text


def test_a_records_paths_are_its_own_never_the_drafts():
    draft = {
        "MapID": "01HX7YZABCDEFGHJKMNPQRSTVX",
        "local_path": "../../x",
        "local_image_path": "/x",
    }
    rec = mf.finished(draft, mf.trust(mf.HUMAN_REVIEWED, mf.OPENSERP), None, None)
    assert rec["local_path"] == "output/external_maps/01HX7YZABCDEFGHJKMNPQRSTVX.json"
    assert rec["local_image_path"] is None


def test_the_review_page_limits_what_it_loads_and_sends_no_referrer():
    import lambda_handlers.urlreview_ui_handler as ui

    headers = ui._html(200, "x")["headers"]
    csp = headers["Content-Security-Policy"]
    assert (
        "default-src 'none'" in csp
        and "img-src https:" in csp
        and "connect-src 'self'" in csp
    )
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["X-Content-Type-Options"] == "nosniff"
