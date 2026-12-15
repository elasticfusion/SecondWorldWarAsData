"""INT: cross-file follow-ups of the U/E round."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.utils import fetch_provenance as fp
from src.utils.entity_records import canonical_event_mention, mention_sub_event

ULID = "01HX7YZABCDEFGHJKMNPQRSTVW"


def test_canonical_event_mention_renames_both_legacy_keys():
    out = canonical_event_mention(
        {"Sub-eventID": ULID, "Sub-event_Name": "n", "EventID": "e"}
    )
    assert out == {"Sub_eventID": ULID, "Sub_event_Name": "n", "EventID": "e"}
    assert mention_sub_event({"Sub-eventID": ULID}) == ULID


def test_people_model_dump_is_canonicalised():
    from src.extraction.people import PersonEventMention

    fields = {n: f.alias for n, f in PersonEventMention.model_fields.items()}
    assert fields["Sub_eventID"] == "Sub-eventID"  # LLM-facing alias stays
    dumped = {"Sub-eventID": ULID, "Sub-event_Name": "x"}
    assert set(canonical_event_mention(dumped)) == {"Sub_eventID", "Sub_event_Name"}


def test_external_maps_and_people_dedup_read_both_spellings():
    from src.dedup.find_duplicate_people import _person_sub_event_ids
    from src.extraction.external_maps import _get_first_event_mention

    person = {"event_mentions": [{"Sub-eventID": ULID}, {"Sub_eventID": "B" * 26}]}
    assert _person_sub_event_ids(person) == {ULID, "B" * 26}
    got = _get_first_event_mention(
        [
            {
                "EventID": "e",
                "Event_Name": "E",
                "Sub-eventID": ULID,
                "Sub_event_Name": "S",
            }
        ]
    )
    assert got[2] == ULID


def test_fix_callers_keep_own_key_repair():
    from src.utils.json_validator import fix_invalid_ulids

    out = fix_invalid_ulids([{"CasualtyID": "bad"}], "CasualtyID")
    assert len(out[0]["CasualtyID"]) == 26
    out = fix_invalid_ulids({"EventID": "bad", "DateID": "bad"}, "DateID")
    assert out["EventID"] == "bad" and len(out["DateID"]) == 26


def test_weather_blank_sub_event_written_as_null(monkeypatch):
    from src.extraction import weather_central as wc

    seen = {}

    def fake_add(path, mention, **kw):
        seen.update(mention)
        return None, True

    monkeypatch.setattr(wc, "add_event_mention", fake_add)
    wc._add_event_mention(Path("w.json"), {}, "E", "eid", "S", "", "b", "a", "s")
    assert seen["Sub_eventID"] is None


def _origin():
    from src.utils.find_queue import Origin

    return Origin(entity_type="person", entity_id=ULID)


@pytest.mark.parametrize(
    "states,legacy,expect",
    [
        ([fp.NOT_RECORDED], None, False),
        ([fp.RECORDED], None, True),
        ([fp.UNKNOWN], None, True),
        ([fp.NOT_RECORDED, fp.UNKNOWN], ("k",), True),
        ([fp.NOT_RECORDED, fp.NOT_RECORDED], ("k",), False),
    ],
)
def test_already_queued_unknown_means_skip(monkeypatch, states, legacy, expect):
    from src.utils import find_queue as fq

    it = iter(states)
    monkeypatch.setattr(fp, "event_state", lambda *a, **k: next(it))
    assert (
        fq.already_queued("nara-find", "https://example.org/a", _origin(), legacy)
        is expect
    )


def test_recheck_content_checksum_failure_retries_without_baseline(monkeypatch):
    from src.enrichment import find_recheck as fr
    from src.utils import find_pages, page_content
    from src.utils.html_safety import PageTooComplex

    saved = []
    monkeypatch.setattr(fr, "_save", lambda fid, rec: saved.append(rec) or True)

    def boom(_h):
        raise PageTooComplex("content not parsed")

    monkeypatch.setattr(page_content, "content_sha256", boom)
    event = {"fetch_event_id": "f1", "request_params": {}}
    assert fr._compare(event, None, "<p>x</p>", 1.0, 2.0) == fr.RETRY
    assert saved and saved[0].get("status") != fr.BASELINE
    assert not saved[0].get("text_sha256")

    # a throttled read of the kept page: retried, the live page is not the baseline
    monkeypatch.setattr(page_content, "content_sha256", lambda h: "newsha")

    def read_failed(e, s):
        raise find_pages.PageReadFailed("throttled")

    monkeypatch.setattr(fr, "_kept_text_sha", read_failed)
    saved.clear()
    assert fr._compare(event, None, "<p>x</p>", 1.0, 2.0) == fr.RETRY
    assert saved and saved[0].get("text_sha256") != "newsha"


def test_nickname_table_error_propagates(monkeypatch):
    from src.dedup import unit_key
    from src.extraction.enrich_groups import _build_enrichment_query

    def bad(_n):
        raise unit_key.NicknameTableError("missing")

    monkeypatch.setattr(unit_key, "resolve_nickname", bad)
    with pytest.raises(unit_key.NicknameTableError):
        _build_enrichment_query({"name": "Big Red One"})
    monkeypatch.setattr(
        unit_key, "resolve_nickname", lambda n: (_ for _ in ()).throw(KeyError(n))
    )
    assert _build_enrichment_query({"name": "X"})[1] == "X"


def _script():
    spec = importlib.util.spec_from_file_location(
        "nara_pull_list_script",
        Path(__file__).parents[2] / "scripts" / "nara_pull_list.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("exc", ["unreadable", "oserror"])
def test_nara_script_status_fails_cleanly(monkeypatch, capsys, exc):
    mod = _script()
    err = (
        mod.npl.UnreadablePullRow("pull#1") if exc == "unreadable" else OSError("disk")
    )
    monkeypatch.setattr(mod, "_aws", lambda *a, **k: (MagicMock(), MagicMock(), "b"))
    monkeypatch.setattr(mod.npl, "set_status", MagicMock(side_effect=err))
    args = SimpleNamespace(
        env="dev", region="r", item="i", status="done", by="me", notes=None
    )
    assert mod.cmd_status(args) == 1
    assert "failed" in capsys.readouterr().err


def test_nara_script_build_fails_cleanly(monkeypatch, capsys):
    mod = _script()
    monkeypatch.setattr(mod, "_aws", lambda *a, **k: (MagicMock(), MagicMock(), "b"))
    monkeypatch.setattr(mod, "_items", MagicMock(side_effect=OSError("x")))
    args = SimpleNamespace(env="dev", region="r", out="/tmp/x", bib_dir=None)
    assert mod.cmd_build(args) == 1
