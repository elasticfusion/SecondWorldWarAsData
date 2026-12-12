"""RC: unknown find-queue state is not "known"; image links use the caption; summary; staleness."""

import json
import os

import pytest

import src.extraction.images as im
from src.enrichment import bibliography_finds as bf
from src.enrichment import openserp_enrichment as oe
from src.ingestion import book_figures as bfig
from src.utils import fetch_provenance as fp
from src.utils import find_queue
from src.utils import observe as ob

ORIGIN = find_queue.Origin(entity_type="person", entity_id="01JPERSON00000000000000001")
URL = "https://example.org/page"


@pytest.fixture(autouse=True)
def _clean():
    ob.reset_counted_warnings()
    find_queue._unknown_reported = 0
    yield
    ob.reset_counted_warnings()
    find_queue._unknown_reported = 0


def _state(monkeypatch, value):
    monkeypatch.setattr(fp, "event_state", lambda provider, key: value)


# --- find_queue -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "states,expected",
    [
        ([fp.NOT_RECORDED], fp.NOT_RECORDED),
        ([fp.RECORDED], fp.RECORDED),
        ([fp.UNKNOWN], fp.UNKNOWN),
        ([fp.UNKNOWN, fp.RECORDED], fp.RECORDED),
        ([fp.NOT_RECORDED, fp.UNKNOWN], fp.UNKNOWN),
    ],
)
def test_queued_state_combines_keys(monkeypatch, states, expected):
    it = iter(states)
    monkeypatch.setattr(fp, "event_state", lambda p, k: next(it))
    legacy = ("old",) if len(states) > 1 else None
    assert find_queue.queued_state("openserp-find", URL, ORIGIN, legacy) == expected


def test_already_queued_stays_true_on_unknown(monkeypatch):
    _state(monkeypatch, fp.UNKNOWN)
    assert find_queue.already_queued("openserp-find", URL, ORIGIN) is True
    _state(monkeypatch, fp.NOT_RECORDED)
    assert find_queue.already_queued("openserp-find", URL, ORIGIN) is False


def test_first_unknown_arms_one_exit_report(monkeypatch):
    """A phase that never calls report_unknown_skips still alerts: the first UNKNOWN registers it
    to run at interpreter exit, once per process."""
    registered = []
    monkeypatch.setattr(find_queue, "_exit_report_armed", False)
    monkeypatch.setattr(find_queue.atexit, "register", registered.append)
    _state(monkeypatch, fp.UNKNOWN)
    find_queue.queued_state("openserp-find", URL, ORIGIN)
    find_queue.queued_state("openserp-find", URL, ORIGIN)
    assert registered == [find_queue.report_unknown_skips]


def test_known_state_arms_no_exit_report(monkeypatch):
    registered = []
    monkeypatch.setattr(find_queue, "_exit_report_armed", False)
    monkeypatch.setattr(find_queue.atexit, "register", registered.append)
    _state(monkeypatch, fp.NOT_RECORDED)
    find_queue.queued_state("openserp-find", URL, ORIGIN)
    assert not registered


def test_report_unknown_skips_alerts_once(monkeypatch):
    errors = []
    monkeypatch.setattr(
        find_queue, "observe_error", lambda *a, **k: errors.append((a, k))
    )
    assert find_queue.report_unknown_skips() == 0 and not errors
    for _ in range(3):
        ob.observe_warn_counted(
            "fetch_provenance", "event_state_unknown", key=("p", "X"), note="n"
        )
    assert find_queue.report_unknown_skips() == 3
    assert errors[0][1]["skipped"] == 3 and "api-cache" in errors[0][1]["note"]
    assert find_queue.report_unknown_skips() == 0  # no second alert without new skips
    assert len(errors) == 1


# --- openserp_enrichment.find_page ---------------------------------------------------------


def test_find_page_unknown_raises_and_is_not_known(monkeypatch):
    _state(monkeypatch, fp.UNKNOWN)
    metrics, notes = [], []
    monkeypatch.setattr(oe, "_metric", lambda n, c=1: metrics.append(n))
    monkeypatch.setattr(oe, "_page_note", lambda w: notes.append(w))
    monkeypatch.setattr(oe, "process_positive_url", lambda *a, **k: pytest.fail("paid"))
    with pytest.raises(find_queue.FindStateUnknown):
        oe.find_page(URL, "t", "s", "ctx", object(), ORIGIN)
    assert "finds_unknown" in metrics and "finds_already_queued" not in metrics
    assert notes == []  # not credited as "known" for paging


def test_find_page_recorded_is_known(monkeypatch):
    _state(monkeypatch, fp.RECORDED)
    metrics, notes = [], []
    monkeypatch.setattr(oe, "_metric", lambda n, c=1: metrics.append(n))
    monkeypatch.setattr(oe, "_page_note", lambda w: notes.append(w))
    assert oe.find_page(URL, "t", "s", "ctx", object(), ORIGIN) is None
    assert "finds_already_queued" in metrics and notes == ["known"]


def test_unknown_leaves_entity_unmarked():
    """FindStateUnknown is a FindNotStored: _search_entity returns None (not marked searched)."""
    assert issubclass(find_queue.FindStateUnknown, oe.FindNotStored)


def test_link_known_raises_on_unknown(monkeypatch):
    _state(monkeypatch, fp.UNKNOWN)
    monkeypatch.setattr(oe, "_metric", lambda *a, **k: None)
    with pytest.raises(find_queue.FindStateUnknown):
        oe._find_known(URL, ORIGIN)
    _state(monkeypatch, fp.RECORDED)
    assert oe._find_known(URL, ORIGIN) == "queued"  # the reason (owner 2026-12-11)
    _state(monkeypatch, fp.NOT_RECORDED)
    oe.reset_known()  # the answer is remembered for a run: a new state is a new run here
    assert oe._find_known(URL, ORIGIN) == ""


# --- bibliography_finds -------------------------------------------------------------------


def test_bib_earlier_unknown_is_not_waiting(monkeypatch):
    _state(monkeypatch, fp.UNKNOWN)
    monkeypatch.setattr(bf, "_existing", lambda *a: None)
    assert bf._earlier(None, "p", URL, ORIGIN) == "unknown"
    _state(monkeypatch, fp.RECORDED)
    assert bf._earlier(None, "p", URL, ORIGIN) == "waiting"
    _state(monkeypatch, fp.NOT_RECORDED)
    assert bf._earlier(None, "p", URL, ORIGIN) is None


def test_bib_unknown_never_waits_for_review():
    assert bf.Queued(queued=1, unknown=1).wait_for_review is False
    assert bf.Queued(queued=1).wait_for_review is True


# --- images ---------------------------------------------------------------------------------

SE = "01JSUBEVENT00000000000000A"
EV = "01JEVENT0000000000000000001"


def _eid(kind, n):
    """The entity id of record ``n`` (images link by ENTITY id, not by mention id: D38)."""
    return f"01J{kind.upper()}{n:020d}"


def _rec(d, kind, n, label, _unused=None):
    d.mkdir(exist_ok=True)
    key = {
        "place": ("PlaceID", "current_name"),
        "date": ("DateID", "date_start"),
    }[kind]
    fname = f"{kind}{n}.json"
    (d / fname).write_text(
        json.dumps(
            {
                key[0]: _eid(kind, n),
                key[1]: label,
                "event_mentions": [{"Sub_eventID": SE}],
            }
        )
    )
    idx = d / "index.json"
    cur = json.loads(idx.read_text()) if idx.exists() else {}
    cur[fname] = fname
    idx.write_text(json.dumps(cur))


def test_caption_disambiguates_place(tmp_path):
    _rec(tmp_path, "place", 1, "Bastogne")
    _rec(tmp_path, "place", 2, "Houffalize")
    ix = im._place_links(tmp_path)
    assert ix.link(SE, "Paratroopers near Houffalize, 1944") == (
        _eid("place", 2),
        "Houffalize",
    )
    assert ix.link(SE, "Troops at Bastogne and Houffalize") == (
        None,
        None,
    )  # names both
    assert ix.link(SE, "A road") == (None, None)  # names none
    assert ix.link(SE) == (None, None)
    assert ix.stats["linked"] == 1 and ix.stats["ambiguous"] == 3


def test_caption_word_boundary(tmp_path):
    _rec(tmp_path, "place", 1, "Metz")
    _rec(tmp_path, "place", 2, "Nancy")
    ix = im._place_links(tmp_path)
    assert ix.link(SE, "Palmetz street") == (None, None)


def test_caption_disambiguates_date(tmp_path):
    _rec(tmp_path, "date", 1, "1944-12-16")
    _rec(tmp_path, "date", 2, "1944-12-20")
    ix = im._date_links(tmp_path)
    assert ix.link(SE, "Photographed on 20 December 1944") == (
        _eid("date", 2),
        "1944-12-20",
    )
    assert ix.link(SE, "December 16, 1944: the attack") == (
        _eid("date", 1),
        "1944-12-16",
    )


def test_no_per_image_warning_and_summary_info(tmp_path, monkeypatch):
    _rec(tmp_path, "place", 1, "Aaa")
    _rec(tmp_path, "place", 2, "Bbb")
    calls = {"info": [], "warn": []}
    monkeypatch.setattr(
        im, "observe_info", lambda *a, **k: calls["info"].append((a, k))
    )
    monkeypatch.setattr(
        im, "observe_warn", lambda *a, **k: calls["warn"].append((a, k))
    )
    ix = im._place_links(tmp_path)
    for _ in range(5):
        ix.link(SE)
    im.report_links(ix)
    assert not calls["warn"]  # 5 images < 10: not a finding
    assert calls["info"][0][1]["ambiguous"] == 5


def test_summary_escalates_when_mostly_ambiguous(tmp_path, monkeypatch):
    _rec(tmp_path, "place", 1, "Aaa")
    _rec(tmp_path, "place", 2, "Bbb")
    warns = []
    monkeypatch.setattr(im, "observe_info", lambda *a, **k: warns.append("info"))
    monkeypatch.setattr(im, "observe_warn", lambda *a, **k: warns.append(k))
    ix = im._place_links(tmp_path)
    for _ in range(10):
        ix.link(SE)
    im.report_links(ix)
    assert isinstance(warns[0], dict) and "Review" in warns[0]["note"]


def test_summary_no_escalation_when_mostly_linked(tmp_path, monkeypatch):
    _rec(tmp_path, "place", 1, "Aaa")
    out = []
    monkeypatch.setattr(im, "observe_info", lambda *a, **k: out.append("info"))
    monkeypatch.setattr(im, "observe_warn", lambda *a, **k: out.append("warn"))
    ix = im._place_links(tmp_path)
    for _ in range(12):
        ix.link(SE)
    im.report_links(ix)
    assert out == ["info"]


def test_index_rebuilt_when_entities_change(tmp_path):
    _rec(tmp_path, "place", 1, "Aaa")
    ix = im._place_links(tmp_path)
    assert ix.link(SE) == (_eid("place", 1), "Aaa") and ix.builds == 1
    assert (
        ix.link(SE) == (_eid("place", 1), "Aaa") and ix.builds == 1
    )  # unchanged: not rebuilt
    _rec(tmp_path, "place", 2, "Bbb")
    os.utime(
        tmp_path / "index.json", ns=(1, 1)
    )  # make the change visible on coarse clocks
    assert ix.link(SE, "Bbb") == (_eid("place", 2), "Bbb")
    assert ix.builds == 2 and ix.rebuilds == 1


# --- book_figures ------------------------------------------------------------------------


def test_read_local_empty_file_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTENT_SYNC_ROOT", str(tmp_path))
    (tmp_path / "empty.png").write_bytes(b"")
    (tmp_path / "full.png").write_bytes(b"x")
    assert bfig._read_local("empty.png") is None
    assert bfig._read_local("full.png") == b"x"
    assert bfig._read_local("nope.png") is None
