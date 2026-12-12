"""L9: slow enrichment steps write back only what they changed, under the lock (no lost writes),
and a refused write is not indexed, counted or left as an orphan download."""

import json

import pytest

import src.extraction.enrich_biographies as eb
import src.extraction.enrich_groups as eg
import src.extraction.enrich_places as ep
import src.extraction.images as images
from src.utils.record_delta import apply_delta


def _read(p):
    return json.loads(p.read_text(encoding="utf-8"))


def _concurrent_edit(path, **fields):
    """A second writer saves ``fields`` into the record while the first is in its slow call."""
    rec = _read(path)
    rec.update(fields)
    path.write_text(json.dumps(rec), encoding="utf-8")


class _Grok:
    model = "grok-test"

    def __init__(self, answer, on_call=None):
        self.answer, self.on_call = answer, on_call

    def extract_json(self, prompt, **kw):
        if self.on_call:
            self.on_call()
        return self.answer


# ---------------------------------------------------------------- groups


def _group(tmp_path):
    f = tmp_path / "g.json"
    f.write_text(json.dumps({"name": "2nd Infantry Division"}))
    return f


def test_group_enrichment_keeps_a_concurrent_write(tmp_path, monkeypatch):
    f = _group(tmp_path)
    seen = {}

    def fake_commit(path, base, mine, scope, entity=None):
        fresh = _read(path)
        apply_delta(fresh, base, mine)
        path.write_text(json.dumps(fresh))
        seen["fresh"] = fresh
        return True

    monkeypatch.setattr(eg, "persist_delta", fake_commit)
    monkeypatch.setattr(eg, "_maybe_source_recheck", lambda d, g: None)
    grok = _Grok(
        {"nickname": "Indianhead"},
        on_call=lambda: _concurrent_edit(f, merged_note="theirs"),
    )
    assert eg.enrich_group(f, grok) is True
    out = _read(f)
    assert out["merged_note"] == "theirs"  # the concurrent writer's field survived
    assert out["enrichment_status"] == "enriched"  # this step's fields landed
    assert out["enrichment_data"]["nickname"] == "Indianhead"


def test_group_enrichment_refused_write_is_not_enriched(tmp_path, monkeypatch):
    f = _group(tmp_path)
    monkeypatch.setattr(eg, "persist_delta", lambda *a, **k: False)
    monkeypatch.setattr(eg, "_maybe_source_recheck", lambda d, g: None)
    assert eg.enrich_group(f, _Grok({"nickname": "Indianhead"})) is False


def test_group_not_found_stamp_is_a_merge_not_an_overwrite(tmp_path, monkeypatch):
    f = _group(tmp_path)
    monkeypatch.setattr(eg, "_maybe_source_recheck", lambda d, g: None)
    calls = []
    monkeypatch.setattr(
        eg,
        "persist_delta",
        lambda p, base, mine, scope, entity=None: calls.append((base, mine)) or True,
    )
    assert eg.enrich_group(f, _Grok(None)) is False
    base, mine = calls[0]
    assert "enrichment_status" not in base and mine["enrichment_status"] == "not_found"


# ---------------------------------------------------------------- places


def test_place_enrichment_keeps_a_concurrent_write(tmp_path, monkeypatch):
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"current_name": "Caen"}))

    def fake_commit(path, base, mine, scope, entity=None):
        fresh = _read(path)
        apply_delta(fresh, base, mine)
        path.write_text(json.dumps(fresh))
        return True

    monkeypatch.setattr(ep, "persist_delta", fake_commit)
    grok = _Grok(
        {"country": "France", "continent": "Europe", "region": "Normandy"},
        on_call=lambda: _concurrent_edit(f, aliases=[{"name": "Cadomus"}]),
    )
    assert ep.enrich_place(f, grok) is True
    out = _read(f)
    assert out["aliases"] == [{"name": "Cadomus"}]
    assert out["hierarchy"]["region"] == "Normandy"


def test_place_enrichment_refused_write_is_not_counted(tmp_path, monkeypatch):
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"current_name": "Caen"}))
    monkeypatch.setattr(ep, "persist_delta", lambda *a, **k: False)
    grok = _Grok({"country": "France", "continent": "Europe", "region": "Normandy"})
    assert ep.enrich_place(f, grok) is False


# ---------------------------------------------------------------- biographies


def test_person_enrichment_commits_only_its_diff(tmp_path, monkeypatch):
    f = tmp_path / "p.json"
    person = {"name": "A B", "PersonID": "P1"}
    monkeypatch.setattr(
        eb,
        "_load_person_for_enrichment",
        lambda p: (person, "A B", {"birth_date": "1900"}),
    )
    monkeypatch.setattr(eb, "_run_enrichment_steps", lambda *a: True)
    monkeypatch.setattr(eb, "_source_award_citations", lambda p: None)
    monkeypatch.setattr(eb, "_derive_and_validate_title_memberships", lambda *a: None)
    import src.extraction.people as people
    import src.utils.wikimedia_client as wc

    monkeypatch.setattr(people, "Person", lambda **k: None)
    monkeypatch.setattr(wc, "lookup_was_transient", lambda *a, **k: False)
    calls = []
    monkeypatch.setattr(
        eb,
        "persist_delta",
        lambda p, base, mine, scope, entity=None: calls.append((base, mine)) or True,
    )
    assert eb.enrich_person_biography(f, object()) is True
    base, mine = calls[0]
    assert "enrichment_status" not in base and mine["enrichment_status"] == "enriched"
    # the snapshot is a copy: mutating the working record did not change it
    assert "biographical_profile" not in base


def test_person_enrichment_refused_write_is_not_counted(tmp_path, monkeypatch):
    person = {"name": "A B"}
    monkeypatch.setattr(
        eb,
        "_load_person_for_enrichment",
        lambda p: (person, "A B", {"birth_date": "1900"}),
    )
    monkeypatch.setattr(eb, "_run_enrichment_steps", lambda *a: True)
    monkeypatch.setattr(eb, "_source_award_citations", lambda p: None)
    monkeypatch.setattr(eb, "_derive_and_validate_title_memberships", lambda *a: None)
    import src.extraction.people as people
    import src.utils.wikimedia_client as wc

    monkeypatch.setattr(people, "Person", lambda **k: None)
    monkeypatch.setattr(wc, "lookup_was_transient", lambda *a, **k: False)
    monkeypatch.setattr(eb, "persist_delta", lambda *a, **k: False)
    assert eb.enrich_person_biography(tmp_path / "p.json", object()) is False


def test_two_member_adds_both_survive(tmp_path):
    g = tmp_path / "g.json"
    g.write_text(json.dumps({"members": []}))
    # the second add runs against the record the first one saved (re-read under the lock)
    assert eb._add_member_to_group(g, "P1", "A", {}) is True
    assert eb._add_member_to_group(g, "P2", "B", {}) is True
    assert eb._add_member_to_group(g, "P1", "A", {}) is False  # already a member
    assert [m["PersonID"] for m in _read(g)["members"]] == ["P1", "P2"]


def test_member_add_sees_a_member_saved_after_the_caller_read(tmp_path, monkeypatch):
    g = tmp_path / "g.json"
    g.write_text(json.dumps({"members": []}))
    real = eb.load_record

    def load_then_other_writer(f, scope, **kw):
        rec = real(f, scope, **kw)
        _concurrent_edit(g, members=[{"PersonID": "P0", "name": "Z"}])
        return rec

    monkeypatch.setattr(eb, "load_record", load_then_other_writer)
    assert eb._add_member_to_group(g, "P1", "A", {}) is True
    assert [m["PersonID"] for m in _read(g)["members"]] == ["P0", "P1"]


# ---------------------------------------------------------------- image place link


def test_content_location_keeps_a_concurrent_write(tmp_path, monkeypatch):
    from src.extraction import image_place_link as ipl

    out = tmp_path
    (out / "images").mkdir()
    imf = out / "images" / "I1.json"
    imf.write_text(json.dumps({"ImageID": "I1", "url": "u"}))
    monkeypatch.setattr(ipl, "_read_place_id", lambda f: "PL1")

    def find_then_other_writer(images_dir, url):
        _concurrent_edit(imf, description="theirs")  # after the scan, before the write
        return imf

    monkeypatch.setattr(ipl, "_find_image_record_by_url", find_then_other_writer)
    monkeypatch.setattr(
        "src.utils.file_lock._guarded_save",
        lambda p, d: p.write_text(json.dumps(d)) or True,
    )
    assert ipl._set_image_content_location(out, "u", tmp_path / "pl.json", "Caen")
    rec = _read(imf)
    assert rec["description"] == "theirs"
    assert rec["contentLocation"] == {"PlaceID": "PL1", "name": "Caen"}


def test_content_location_refused_save_is_false(tmp_path, monkeypatch):
    from src.extraction import image_place_link as ipl

    (tmp_path / "images").mkdir()
    imf = tmp_path / "images" / "I1.json"
    imf.write_text(json.dumps({"ImageID": "I1", "url": "u"}))
    monkeypatch.setattr(ipl, "_read_place_id", lambda f: "PL1")
    monkeypatch.setattr(ipl, "_find_image_record_by_url", lambda d, u: imf)
    monkeypatch.setattr("src.utils.file_lock._guarded_save", lambda p, d: False)
    assert ipl._set_image_content_location(tmp_path, "u", tmp_path / "pl", "C") is False


# ---------------------------------------------------------------- images: refused record


def _refused_image_run(tmp_path, monkeypatch, accept):
    storage = tmp_path / "files"
    storage.mkdir()
    (storage / "I1.jpg").write_bytes(b"x")
    record = {"ImageID": "I1", "url": "http://x/y.jpg"}
    monkeypatch.setattr(
        images, "_process_single_image", lambda *a, **k: (record, "images/files/I1.jpg")
    )
    monkeypatch.setattr(images, "_stamp_map_check", lambda r, v: None)
    registered = []
    monkeypatch.setattr(images, "register_image", lambda b, f: registered.append(f))
    monkeypatch.setattr(
        "src.utils.file_lock.write_json_with_lock", lambda *a, **k: accept
    )
    index, urls = {}, set()
    images_dir = tmp_path / "images"
    images_dir.mkdir()
    result = images._extract_one_image(
        {"url": "http://x/y.jpg", "alt_text": "a"},
        None,
        "book",
        tmp_path,
        tmp_path,
        True,
        storage,
        None,
        images_dir,
        index,
        urls,
    )
    return result, index, urls, registered, storage


def test_refused_image_record_is_not_indexed_and_its_download_is_removed(
    tmp_path, monkeypatch
):
    result, index, urls, registered, storage = _refused_image_run(
        tmp_path, monkeypatch, accept=False
    )
    assert result == (0, 0, 0)
    assert index == {} and urls == set() and registered == []
    assert not (storage / "I1.jpg").exists()


def test_written_image_record_is_indexed_and_keeps_its_download(tmp_path, monkeypatch):
    result, index, urls, registered, storage = _refused_image_run(
        tmp_path, monkeypatch, accept=True
    )
    assert result == (1, 1, 0)
    assert index == {"I1": "I1.json"} and registered == ["I1.json"]
    assert (storage / "I1.jpg").exists()


@pytest.mark.parametrize("local_copy", [None, ""])
def test_orphan_removal_without_a_download_is_a_noop(tmp_path, local_copy):
    images._remove_orphan_download(local_copy, tmp_path, "I1")
