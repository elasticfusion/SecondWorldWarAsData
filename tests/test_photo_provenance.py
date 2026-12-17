"""Photo provenance (owner findings C-H): licence evidence, one record per stored photo file linked
both ways, group shots, duplicate merges that keep photos, the same photo as dedup evidence, the
orphan report and the deterministic repairs."""

import json
from typing import Any, Dict

import pytest

from src.enrichment import photo_licence as pl
from src.extraction import caption_names as cn
from src.utils import photo_pending as pp
from src.utils import photo_records as pr

P1 = "01HPRSN0000000000000000001"
P2 = "01HPRSN0000000000000000002"
P3 = "01HPRSN0000000000000000003"
SHA = "sha256:" + "ab" * 32
SHA2 = "sha256:" + "cd" * 32


def _read(sha=SHA):
    """The stored photo record (the test fails when there is none)."""
    rec = pr.read_record(sha)
    assert rec is not None, f"no record for {sha}"
    return rec


def _entry(sha=SHA, **kw) -> Dict[str, Any]:
    e: Dict[str, Any] = {
        "url": "https://img.example.org/a.jpg",
        "source": "openserp",
        "candidate_source": "openserp",
        "source_page_url": "https://example.org/page",
        "sha256": sha,
        "local_path": f"output/photos/files/{sha[7:]}.jpg",
        "copyright_status": "assumed_public_domain",
    }
    e.update(kw)
    return e


# --- licence evidence --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "page,image,basis,domain",
    [
        (
            "https://www.dvidshub.net/image/1",
            "https://cdn.x.net/a.jpg",
            "us_government",
            "www.dvidshub.net",
        ),
        (
            "https://history.army.mil/x",
            "https://a.org/i.jpg",
            "us_government",
            "history.army.mil",
        ),
        ("https://www.archives.gov/p", None, "us_archive", "www.archives.gov"),
        ("https://www.loc.gov/pictures/1", None, "us_archive", "www.loc.gov"),
        (
            None,
            "https://upload.wikimedia.org/wikipedia/commons/a/ab/X.jpg",
            "wikimedia_unstated",
            "upload.wikimedia.org",
        ),
        (
            "https://en.wikipedia.org/wiki/X",
            "https://i.pinimg.com/a.jpg",
            "wikimedia_unstated",
            "en.wikipedia.org",
        ),
        (
            "https://www.pinterest.com/pin/1",
            "https://i.pinimg.com/a.jpg",
            "unknown",
            "www.pinterest.com",
        ),
        # the page decides; the image's host is only the fallback
        (
            "https://blog.example.com/p",
            "https://x.dvidshub.net/a.jpg",
            "us_government",
            "blog.example.com",
        ),
        ("", "", "unknown", None),
    ],
)
def test_licence_evidence_classifies_the_source(page, image, basis, domain):
    got = pl.licence_evidence(page, image)
    assert got["basis"] == basis and got["source_domain"] == domain


def test_wikimedia_evidence_carries_the_stated_licence_and_others_do_not():
    assert (
        pl.licence_evidence(
            "https://commons.wikimedia.org/wiki/File:X.jpg", None, "CC BY-SA 4.0"
        )["licence_text"]
        == "CC BY-SA 4.0"
    )
    assert "licence_text" not in pl.licence_evidence(
        "https://example.com/p", None, "CC0"
    )


def test_book_evidence_names_the_book_and_its_licence():
    assert pl.book_evidence("USA-E-XChannel", "public_domain") == {
        "basis": "book",
        "source_domain": "book:USA-E-XChannel",
        "licence_text": "public_domain",
    }


# --- photo records -----------------------------------------------------------------------------


def test_a_record_is_written_once_per_file_and_depicts_grow():
    assert pr.write_record(_entry(), pr.depicts_from_key(f"people#{P1}", "Dill"))
    assert pr.write_record(_entry(), pr.depicts_from_key(f"people#{P2}", "John Dill"))
    rec = _read(SHA)
    assert [d["PersonID"] for d in rec["depicts"]] == [P1, P2]
    assert rec["PhotoID"] and rec["sha256"] == SHA
    # the same entity again changes nothing
    before = pr.read_record(SHA)
    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P1}", "Dill"))
    assert pr.read_record(SHA) == before


def test_the_first_finders_provenance_is_kept():
    pr.write_record(_entry(caption="first"), [])
    pr.write_record(_entry(caption="second", source_page_url="https://other.org/"), [])
    rec = _read(SHA)
    assert (
        rec["caption"] == "first"
        and rec["source_page_url"] == "https://example.org/page"
    )


def test_an_invalid_record_is_refused_and_said(monkeypatch):
    said = []
    monkeypatch.setattr(pr, "observe_error", lambda *a, **k: said.append(a[1]))
    bad = _entry(licence_evidence={"basis": "x", "surprise": 1})
    assert pr.write_record(bad, []) is False
    assert said == ["invalid_record"] and pr.read_record(SHA) is None


def test_an_entry_without_a_checksum_has_no_record(monkeypatch):
    said = []
    monkeypatch.setattr(pr, "observe_error", lambda *a, **k: said.append(a[1]))
    assert pr.write_record({"url": "u"}, []) is False and said == ["no_checksum"]


def test_depicts_items_for_every_entity_kind():
    assert pr.depicts_item("people_groups", P1, "505th", None) == {
        "GroupID": P1,
        "name_as_captioned": "505th",
        "position": None,
    }
    assert pr.depicts_item("weather", P1) is None
    assert pr.depicts_from_key("people#", "x") == []


def test_repoint_moves_the_merged_away_entity_to_the_survivor():
    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P1}", "Ramsay"))
    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P2}", "Ramsey"))
    assert pr.repoint([_entry()], "people", P2, P1) == 1
    assert [d["PersonID"] for d in _read(SHA)["depicts"]] == [P1]
    assert pr.repoint([_entry(sha=SHA2)], "people", P2, P1) == 0  # no record: skipped


# --- a merge keeps the merged-away record's photos ---------------------------------------------


def test_merge_images_unions_by_checksum_then_url():
    from src.utils.entity_records import merge_images

    primary = {"images": [_entry(), {"url": "https://a.org/1.jpg"}]}
    secondary = {
        "images": [
            _entry(
                url="https://mirror.org/same-bytes.jpg"
            ),  # same sha256: the same photo
            {"url": "https://a.org/1.jpg"},  # same url
            _entry(sha=SHA2, url="https://b.org/2.jpg"),
        ]
    }
    added = merge_images(primary, secondary)
    assert [a["sha256"] for a in added] == [SHA2]
    assert len(primary["images"]) == 3
    assert merge_images(primary, {}) == []


def test_a_people_merge_carries_the_photos_and_repoints_their_records(tmp_path):
    from src.dedup import merge as m

    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P2}", "Ramsey"))
    people = tmp_path / "people"
    people.mkdir()
    for pid, name, imgs in ((P1, "Bertram H. Ramsay", []), (P2, "Ramsey", [_entry()])):
        rec = {"PersonID": pid, "name": name, "images": imgs, "event_mentions": []}
        (people / f"{name.lower().replace(' ', '_').replace('.', '')}.json").write_text(
            json.dumps(rec)
        )
    plist = [
        {"filename": "bertram_h_ramsay.json", "name": "Bertram H. Ramsay"},
        {"filename": "ramsey.json", "name": "Ramsey"},
    ]
    assert m.do_merge(people, plist, 0)
    survivor = json.loads((people / "bertram_h_ramsay.json").read_text())
    assert [i["sha256"] for i in survivor["images"]] == [SHA]
    assert [d["PersonID"] for d in _read(SHA)["depicts"]] == [P1]


# --- the same photo as dedup evidence ----------------------------------------------------------


def test_same_photo_is_a_reason_only_for_web_photos():
    from src.dedup.find_duplicate_people import _check_same_photo

    a = {"images": [_entry()]}
    b = {"images": [_entry(url="https://other.org/copy.jpg")]}
    reasons, weight = _check_same_photo(a, b)
    assert reasons == [f"same_photo: {'ab' * 6}"] and weight > 0
    book = {"images": [{"url": "x", "sha256": SHA, "source": "document:B"}]}
    assert _check_same_photo(a, book) == ([], 0.0)  # a group shot is no evidence
    assert _check_same_photo(a, {"images": [_entry(sha=SHA2)]}) == ([], 0.0)


def test_same_photo_raises_a_pairs_score():
    from src.dedup.find_duplicate_people import _score_pair

    base = {"name": "Dill", "event_mentions": [], "images": []}
    other = {"name": "John Dill", "event_mentions": [], "images": []}
    _, without = _score_pair(base, other, {})
    shared = [_entry()]
    reasons, with_photo = _score_pair(
        {**base, "images": shared}, {**other, "images": shared}, {}
    )
    assert with_photo > without and any(r.startswith("same_photo") for r in reasons)


# --- captions: titles, positions ---------------------------------------------------------------


def test_the_tehran_caption_gives_three_names_in_order():
    got = cn.parse_caption_depicted(
        "TEHRAN CONFERENCE. Left to right: Marshal Stalin, President Roosevelt, and Prime Minister Churchill."
    )
    assert got == [("Stalin", 1), ("Roosevelt", 2), ("Churchill", 3)]


def test_right_to_left_positions_count_from_the_left_and_other_cues_have_none():
    assert cn.parse_caption_depicted(
        "Right to left: General Bradley, General Patton."
    ) == [
        ("Bradley", 2),
        ("Patton", 1),
    ]
    got = cn.parse_caption_depicted(
        "Upper left, General Marcks; upper right, General Dollmann."
    )
    assert got and all(pos is None for _, pos in got)
    assert cn.parse_caption_depicted("") == []


def test_stacked_titles_are_all_stripped():
    assert cn._clean_name("General of the Army Marshall") == "Marshall"
    assert cn._clean_name("Prime Minister Churchill") == "Churchill"


# --- group shots: the linker ------------------------------------------------------------------


def _world(tmp_path):
    out = tmp_path / "output"
    (out / "people").mkdir(parents=True)
    (out / "images").mkdir()
    people = {
        P1: "Joseph Stalin",
        P2: "Franklin D. Roosevelt",
        P3: "Churchill",
    }
    for pid, name in people.items():
        rec = {"PersonID": pid, "name": name, "event_mentions": []}
        (
            out / "people" / f"{name.lower().replace(' ', '_').replace('.', '')}.json"
        ).write_text(json.dumps(rec))
    image_id = "01HMAGE0000000000000000001"
    url = "contentrepository/B/_figures/files/p0143-0.png"
    (out / "images" / f"{image_id}.json").write_text(
        json.dumps(
            {
                "ImageID": image_id,
                "url": url,
                "local_copy": f"images/files/{image_id}.png",
                "license": "public_domain",
                "copyright_date": "1951",
                "caption": "x",
            }
        )
    )
    doc = {
        "book": "B",
        "license": "public_domain",
        "copyright_date": "1951",
        "images": [
            {
                "url": url,
                "caption": "TEHRAN CONFERENCE. Left to right: Marshal Stalin, President Roosevelt, "
                "Prime Minister Churchill, and Mr. Hopkins.",
            }
        ],
    }
    return out, doc, image_id


def test_a_group_shot_is_linked_to_every_person_it_names(tmp_path):
    from src.extraction.image_person_link import link_images_to_people

    out, doc, image_id = _world(tmp_path)
    summary = link_images_to_people([doc], out / "people")
    assert summary["linked"] == 3
    image = json.loads((out / "images" / f"{image_id}.json").read_text())
    assert [(d["PersonID"], d["position"]) for d in image["depicts"]] == [
        (P1, 1),
        (P2, 2),
        (P3, 3),
    ]
    assert image["unmatched_names"] == ["Hopkins"]
    for f in (out / "people").glob("*.json"):
        rec = json.loads(f.read_text())
        (entry,) = rec["images"]
        assert entry["ImageID"] == image_id
        assert entry["local_path"] == f"output/images/files/{image_id}.png"
        assert entry["copyright_status"] == "public_domain"
        assert entry["copyright_date"] == "1951"
        assert entry["licence_evidence"]["basis"] == "book"
        assert entry["vision_check"] == "pending"  # honest: no vision call was made
    # a second run changes nothing
    assert link_images_to_people([doc], out / "people")["linked"] == 0


def test_unmatched_names_are_one_actionable_warning_per_run(tmp_path, monkeypatch):
    from src.extraction import image_person_link as ipl

    said = []
    monkeypatch.setattr(ipl, "observe_warn", lambda *a, **k: said.append((a[1], k)))
    out, doc, _ = _world(tmp_path)
    ipl.link_images_to_people([doc], out / "people")
    ((_, fields),) = [s for s in said if s[0] == "unmatched_names"]
    assert fields["count"] == 1 and "Hopkins" in fields["sample"] and fields["note"]


def test_an_older_person_entry_is_completed_not_duplicated(tmp_path):
    from src.extraction.image_person_link import link_images_to_people

    out, doc, image_id = _world(tmp_path)
    f = out / "people" / "joseph_stalin.json"
    rec = json.loads(f.read_text())
    rec["images"] = [
        {"url": doc["images"][0]["url"], "title": "old", "source": "document:B"}
    ]
    f.write_text(json.dumps(rec))
    link_images_to_people([doc], out / "people")
    (entry,) = json.loads(f.read_text())["images"]
    assert entry["title"] == "old" and entry["ImageID"] == image_id


# --- orphans and repairs -----------------------------------------------------------------------


def _tree(tmp_path):
    out = tmp_path / "out"
    (out / "people").mkdir(parents=True)
    held = _entry()
    (out / "people" / "a.json").write_text(
        json.dumps({"PersonID": P1, "name": "A Dill", "images": [held]})
    )
    return out, held


def test_the_orphan_report_lists_files_nobody_holds_with_their_provenance(tmp_path):
    from scripts.photo_orphans import build_report

    out, held = _tree(tmp_path)
    other = _entry(sha=SHA2, url="https://x.org/o.jpg")
    pr._LOCAL_DIR = tmp_path / "records"
    pr.write_record(other, pr.depicts_from_key(f"people#{P2}", "Gone"))
    pr.write_record(held, pr.depicts_from_key(f"people#{P1}", "A Dill"))
    names = [SHA[7:] + ".jpg", SHA2[7:] + ".jpg", "e" * 64 + ".jpg"]
    report = build_report(names, out, tmp_path / "records")
    assert (report["files"], report["held"], report["orphans"]) == (3, 1, 2)
    by_file = {o["file"]: o for o in report["orphan_files"]}
    with_record = by_file[SHA2[7:] + ".jpg"]
    assert with_record["has_record"] and with_record["url"] == "https://x.org/o.jpg"
    assert with_record["depicts_not_holding"][0]["PersonID"] == P2
    assert not by_file["e" * 64 + ".jpg"]["has_record"]
    assert "no photo record" in by_file["e" * 64 + ".jpg"]["why"]


def test_a_book_figure_copy_is_not_a_photo_store_file(tmp_path):
    out, _ = _tree(tmp_path)
    (out / "people" / "b.json").write_text(
        json.dumps(
            {
                "PersonID": P2,
                "name": "B",
                "images": [{"local_path": "output/images/files/x.png"}],
            }
        )
    )
    assert "x.png" not in pr.entity_references(out)


def test_repairs_fix_the_lost_page_the_period_no_and_the_licence_evidence():
    from scripts import repair_photo_records as rp

    img = _entry(
        url="https://upload.wikimedia.org/wikipedia/commons/a/ab/Ike.jpg",
        source_page_url="https://upload.wikimedia.org/wikipedia/commons/a/ab/Ike.jpg",
        page_sha256="sha256:" + "1" * 64,
        period_photo="no",
    )
    counts = rp._repair_record({"images": [img]}, detach_period_no=False)
    assert counts["page_fixed"] == 1 and counts["licence_added"] == 1
    assert img["source_page_url"] == "https://commons.wikimedia.org/wiki/File:Ike.jpg"
    assert img["page_sha256"] is None and img["needs_review"] is True
    assert "period_photo is no" in img["review_reason"]
    assert img["licence_evidence"]["basis"] == "wikimedia_unstated"
    again = rp._repair_record({"images": [img]}, detach_period_no=False)
    assert not any(again.values())  # idempotent


def test_a_lost_page_with_no_derivation_is_cleared_and_flagged():
    from scripts import repair_photo_records as rp

    img = _entry(
        url="https://i.pinimg.com/a.jpg", source_page_url="https://i.pinimg.com/a.jpg"
    )
    assert rp.fix_lost_page(img)
    assert img["source_page_url"] is None and "lost" in img["review_reason"]


def test_detaching_period_no_photos_is_opt_in():
    from scripts import repair_photo_records as rp

    rec = {"images": [_entry(period_photo="no"), _entry(sha=SHA2, period_photo="yes")]}
    assert rp._repair_record(rec, False)["period_no_detached"] == 0
    assert len(rec["images"]) == 2
    assert rp._repair_record(rec, True)["period_no_detached"] == 1
    assert [i["period_photo"] for i in rec["images"]] == ["yes"]


def test_a_generic_merge_keeps_the_photos_of_the_merged_away_record(tmp_path):
    from src.dedup import merge as m

    root = tmp_path / "output"
    d = root / "places"
    d.mkdir(parents=True)
    pr.write_record(_entry(), pr.depicts_from_key(f"places#{P2}", "Caen"))
    for pid, name, imgs in ((P1, "Caen", []), (P2, "Caen city", [_entry()])):
        rec = {
            "PlaceID": pid,
            "current_name": name,
            "event_mentions": [],
            "aliases": [],
            "images": imgs,
        }
        (d / f"{pid}.json").write_text(json.dumps(rec))
    members = [
        {"filename": f"{P1}.json", "name": "Caen"},
        {"filename": f"{P2}.json", "name": "Caen city"},
    ]
    assert m.merge_generic(d, members, 0, id_field="PlaceID") == "Caen"
    survivor = json.loads((d / f"{P1}.json").read_text())
    assert [i["sha256"] for i in survivor["images"]] == [SHA]
    assert [x["PlaceID"] for x in _read(SHA)["depicts"]] == [P1]


# === review fixes ===============================================================================
# --- licence: archives, unstated Wikimedia licences, hostile upload URLs, plain text ----------------


def test_archives_are_likely_public_domain_not_certain_and_unstated_wikimedia_says_so():
    got = pl.licence_evidence("https://www.loc.gov/pictures/1", None)
    assert got["basis"] == "us_archive" and "check rights" in got["licence_text"]
    got = pl.licence_evidence("https://www.archives.gov/x", None)
    assert got["basis"] == "us_archive"
    got = pl.licence_evidence("https://commons.wikimedia.org/wiki/File:X.jpg", None)
    assert (
        got["basis"] == "wikimedia_unstated"
        and "no licence stated" in got["licence_text"]
    )
    unknown = pl.licence_evidence(
        "https://commons.wikimedia.org/wiki/File:X.jpg", None, "unknown"
    )
    assert unknown["basis"] == "wikimedia_unstated"
    # a .gov host that is not an archive stays a US-government source
    assert (
        pl.licence_evidence("https://www.defense.gov/a", None)["basis"]
        == "us_government"
    )


@pytest.mark.parametrize(
    "image",
    [
        "https://upload.wikimedia.org/wikipedia/x@evil.com:80/a/ab/N.jpg",
        "https://upload.wikimedia.org/wikipedia/evil.com%5c/a/ab/N.jpg",
        "https://upload.wikimedia.org/wikipedia/evil.com/a/ab/N.jpg",
        "https://upload.wikimedia.org/wikipedia/en.evil/a/ab/N.jpg",
        "https://upload.wikimedia.org/wikipedia/EN/a/ab/N.jpg",
    ],
)
def test_a_hostile_wiki_segment_never_becomes_a_host(image):
    assert pl.wikimedia_file_page(image) is None


def test_real_wiki_segments_still_give_their_file_page():
    f = pl.wikimedia_file_page
    assert f("https://upload.wikimedia.org/wikipedia/commons/a/ab/N.jpg") == (
        "https://commons.wikimedia.org/wiki/File:N.jpg"
    )
    assert f("https://upload.wikimedia.org/wikipedia/en/a/ab/N.jpg") == (
        "https://en.wikipedia.org/wiki/File:N.jpg"
    )
    assert f("https://upload.wikimedia.org/wikipedia/zh-min/a/ab/N.jpg") == (
        "https://zh-min.wikipedia.org/wiki/File:N.jpg"
    )


def test_stored_text_is_plain_text():
    assert (
        pl.plain_text("<b>CC BY-SA</b> 4.0 &amp; <script>x()</script>")
        == "CC BY-SA 4.0 &"
    )
    assert pl.plain_text("&lt;img src=x onerror=alert(1)&gt;Caption") == "Caption"
    assert (
        pl.plain_text("&amp;lt;b&amp;gt;deep") == "deep"
    )  # double-encoded: still stripped
    assert pl.plain_text("  ") is None and pl.plain_text(None) is None
    ev = pl.licence_evidence(
        "https://commons.wikimedia.org/wiki/File:X.jpg", None, "<i>CC0</i>"
    )
    assert ev["licence_text"] == "CC0"
    assert (
        pl.book_evidence("B", "<b>public_domain</b>")["licence_text"] == "public_domain"
    )


# --- photo record: sources, stronger licence, closed schema, lock ------------------------------


def test_a_second_finder_adds_its_page_to_sources_and_keeps_the_first():
    pr.write_record(_entry(candidate_added_at="t1"), [])
    pr.write_record(
        _entry(
            url="https://mirror.org/b.jpg",
            source_page_url="https://mirror.org/page",
            candidate_added_at="t2",
        ),
        [],
    )
    rec = _read(SHA)
    assert rec["source_page_url"] == "https://example.org/page"
    assert [s["source_page_url"] for s in rec["sources"]] == [
        "https://example.org/page",
        "https://mirror.org/page",
    ]
    assert [s["found_at"] for s in rec["sources"]] == ["t1", "t2"]
    before = pr.read_record(SHA)
    pr.write_record(
        _entry(candidate_added_at="t1"), []
    )  # the same page again: no change
    assert pr.read_record(SHA) == before


def test_a_stronger_licence_replaces_unknown_but_never_a_stated_one():
    unknown = {"basis": "unknown", "source_domain": "example.org"}
    gov = pl.licence_evidence("https://www.dvidshub.net/i/1", None)
    wiki = pl.licence_evidence("https://commons.wikimedia.org/wiki/File:X", None, "CC0")
    pr.write_record(_entry(licence_evidence=unknown), [])
    pr.write_record(
        _entry(source_page_url="https://www.dvidshub.net/i/1", licence_evidence=gov), []
    )
    rec = _read(SHA)
    assert rec["licence_evidence"]["basis"] == "us_government"
    pr.write_record(_entry(source_page_url="https://c.org/", licence_evidence=wiki), [])
    assert _read(SHA)["licence_evidence"]["basis"] == "us_government"
    # every source keeps the evidence its own page gave
    assert {s["licence_evidence"]["basis"] for s in _read(SHA)["sources"]} == {
        "unknown",
        "us_government",
        "wikimedia",
    }


def test_a_record_written_before_sources_existed_lists_its_own_first_source():
    legacy = {
        "PhotoID": pr.build_record(_entry(), [])["PhotoID"],
        "sha256": SHA,
        "local_path": _entry()["local_path"],
        "depicts": [],
        "_schema_version": "1",
        "url": "https://img.example.org/a.jpg",
        "source_page_url": "https://example.org/page",
    }
    out = pr.build_record(
        _entry(source_page_url="https://other.org/p", url="https://o.org/i.jpg"),
        [],
        legacy,
    )
    assert [s["source_page_url"] for s in out["sources"]] == [
        "https://example.org/page",
        "https://other.org/p",
    ]


def test_the_record_schema_is_closed_and_pins_the_file_path():
    from jsonschema import Draft7Validator

    from src.schemas.photo_fields import PHOTO_RECORD_SCHEMA

    good = pr.build_record(_entry(), [])
    v = Draft7Validator(PHOTO_RECORD_SCHEMA)
    assert not list(v.iter_errors(good)) and good["_schema_version"]
    assert list(v.iter_errors({**good, "surprise": 1}))
    assert list(v.iter_errors({**good, "depicts": {}}))
    for path in (
        "output/photos/files/../../x.jpg",
        "/etc/passwd",
        "output/images/files/" + "a" * 64 + ".jpg",
        "output/photos/files/abc.jpg",
    ):
        assert list(v.iter_errors({**good, "local_path": path})), path


def _s3_like(monkeypatch):
    """A store that counts as S3 (``S3Storage`` is replaced by this class for the test) and keeps
    its files in the local test directory."""
    from src.utils.storage import LocalStorage

    class _S3Like:
        def __init__(self):
            self._l = LocalStorage(pr._LOCAL_DIR)

        def exists(self, *a):
            return self._l.exists(*a)

        def read_json(self, *a):
            return self._l.read_json(*a)

        def write_json(self, *a):
            return self._l.write_json(*a)

    monkeypatch.setattr("src.utils.storage.S3Storage", _S3Like)
    return _S3Like()


class _FakeTable:
    def __init__(self):
        self.calls = []

    def put_item(self, **kw):
        self.calls.append(("put", kw["Item"]["cache_key"]))

    def delete_item(self, **kw):
        self.calls.append(("delete", kw["Key"]["cache_key"]))


def test_on_s3_every_record_write_runs_under_the_shared_record_lock(monkeypatch):
    store = _s3_like(monkeypatch)
    table = _FakeTable()
    monkeypatch.setattr(pr, "_store", lambda: store)
    monkeypatch.setattr("src.utils.aws_clients.get_dynamo_table", lambda *a, **k: table)
    assert pr.write_record(_entry(), pr.depicts_from_key(f"people#{P1}", "A"))
    key = f"reclock#output/photos/records/{SHA[7:]}.json"
    assert table.calls == [("put", key), ("delete", key)]
    table.calls.clear()
    assert pr.repoint([_entry()], "people", P1, P2) == 1
    assert pr.unlink_depicts(SHA, "people", P2, "why")
    assert [c[0] for c in table.calls] == ["put", "delete", "put", "delete"]


def test_a_lock_that_cannot_be_taken_is_said_and_the_record_is_not_changed(monkeypatch):
    said = []
    store = _s3_like(monkeypatch)
    monkeypatch.setattr(pr, "_store", lambda: store)
    monkeypatch.setattr(pr, "observe_error", lambda *a, **k: said.append(a[1]))

    def _no_table(*a, **k):
        raise RuntimeError("no table")

    monkeypatch.setattr("src.utils.aws_clients.get_dynamo_table", _no_table)
    assert pr.write_record(_entry(), []) is False
    assert (
        said == ["lock_failed"]
        and not pr._LOCAL_DIR.joinpath(f"{SHA[7:]}.json").exists()
    )


def test_unlink_flags_a_record_nothing_depicts_and_patch_fixes_sources():
    pr.write_record(
        _entry(url="https://i.org/a.jpg", source_page_url="https://i.org/a.jpg"),
        pr.depicts_from_key(f"people#{P1}", "A"),
    )
    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P2}", "B"))
    assert pr.unlink_depicts(SHA, "people", P1, "gone")
    rec = _read(SHA)
    assert [d["PersonID"] for d in rec["depicts"]] == [P2] and not rec.get(
        "needs_review"
    )
    assert pr.unlink_depicts(SHA, "people", P2, "nobody depicts it")
    rec = _read(SHA)
    assert rec["depicts"] == [] and rec["needs_review"] is True
    assert rec["review_reason"] == "nobody depicts it"
    assert pr.unlink_depicts(SHA, "people", P2, "x") is False  # already gone
    assert pr.patch_record(
        SHA,
        {"source_page_url": None, "page_sha256": None},
        bad_page="https://i.org/a.jpg",
    )
    rec = _read(SHA)
    assert rec["source_page_url"] is None
    assert [s["source_page_url"] for s in rec["sources"]] == [
        None,
        "https://example.org/page",
    ]


# --- merges: photos survive, repoint only after the merge is real -----------------------------------


def test_merge_images_completes_the_kept_duplicate_from_the_secondary():
    from src.utils.entity_records import merge_images

    kept = _entry(caption=None, phash=None, vision_reason="mine")
    primary = {"images": [kept]}
    secondary = {
        "images": [
            _entry(
                caption="Gen. Dill",
                phash="abc",
                vision_reason="theirs",
                licence_evidence={"basis": "unknown", "source_domain": None},
            )
        ]
    }
    assert merge_images(primary, secondary) == []
    (img,) = primary["images"]
    assert img["caption"] == "Gen. Dill" and img["phash"] == "abc"
    assert img["vision_reason"] == "mine"  # never overwritten
    assert img["licence_evidence"]["basis"] == "unknown"


def _places(tmp_path):
    d = tmp_path / "output" / "places"
    d.mkdir(parents=True)
    pr.write_record(_entry(), pr.depicts_from_key(f"places#{P2}", "Caen city"))
    for pid, name, imgs in ((P1, "Caen", []), (P2, "Caen city", [_entry()])):
        (d / f"{pid}.json").write_text(
            json.dumps(
                {
                    "PlaceID": pid,
                    "current_name": name,
                    "event_mentions": [],
                    "aliases": [],
                    "images": imgs,
                }
            )
        )
    return d, [
        {"filename": f"{P1}.json", "name": "Caen"},
        {"filename": f"{P2}.json", "name": "Caen city"},
    ]


def test_a_pipeline_generic_merge_repoints_only_after_every_secondary_merged(
    tmp_path, monkeypatch
):
    from src.dedup import merge as m

    d, members = _places(tmp_path)
    seen = []
    real = m.apply_photo_moves
    monkeypatch.setattr(
        m, "apply_photo_moves", lambda moves: seen.append(list(moves)) or real(moves)
    )
    assert m.merge_generic(d, members, 0, id_field="PlaceID") == "Caen"
    assert len(seen) == 1 and seen[0][0][:3] == ("places", P2, P1)
    assert [x["PlaceID"] for x in _read(SHA)["depicts"]] == [P1]


def test_do_merge_hands_the_moves_to_the_caller_and_repoints_nothing_itself(tmp_path):
    from src.dedup import merge as m

    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P2}", "Ramsey"))
    people = tmp_path / "people"
    people.mkdir()
    for pid, name, imgs in ((P1, "Bertram H. Ramsay", []), (P2, "Ramsey", [_entry()])):
        rec = {"PersonID": pid, "name": name, "images": imgs, "event_mentions": []}
        (people / f"{name.lower().replace(' ', '_').replace('.', '')}.json").write_text(
            json.dumps(rec)
        )
    plist = [
        {"filename": "bertram_h_ramsay.json", "name": "Bertram H. Ramsay"},
        {"filename": "ramsey.json", "name": "Ramsey"},
    ]
    moves = []
    assert m.do_merge(people, plist, 0, moves)
    assert [(t, o, n) for t, o, n, _ in moves] == [("people", P2, P1)]
    assert [d["PersonID"] for d in _read(SHA)["depicts"]] == [P2]  # not yet
    assert m.apply_photo_moves(moves) == 1
    assert [d["PersonID"] for d in _read(SHA)["depicts"]] == [P1]


def test_a_failed_repoint_is_said_and_never_raises(monkeypatch):
    from src.dedup import merge as m

    said = []
    monkeypatch.setattr(m, "observe_error", lambda *a, **k: said.append(a[1]))

    def _boom(*a, **k):
        raise OSError("s3 down")

    monkeypatch.setattr(pr, "repoint", _boom)
    assert m.apply_photo_moves([("people", P2, P1, [_entry()])]) == 0
    assert said == ["photo_repoint_failed"]


class _Store:
    def __init__(self):
        self.data = {}

    def read_json(self, k):
        return json.loads(json.dumps(self.data[k]))

    def write_json(self, k, v):
        self.data[k] = json.loads(json.dumps(v))

    def write_bytes(self, k, v):
        self.data[k] = v

    def delete(self, k):
        self.data.pop(k, None)

    def exists(self, k):
        return k in self.data

    def list_files(self, prefix, pattern="*.json"):
        return sorted(k for k in self.data if k.startswith(prefix.rstrip("/") + "/"))


def _queued():
    out = []
    for f in sorted(pp._LOCAL_DIR.glob("*.json")):
        d = json.loads(f.read_text())
        out.append((d["entity"], d["old_id"], d["new_id"]))
    return out


@pytest.fixture
def ui(monkeypatch):
    import lambda_handlers.dedup_ui_handler as handler

    monkeypatch.setattr(handler, "_append_to_manifest", lambda keys: None)
    return handler


@pytest.mark.parametrize(
    "kind,entity,field,name_field",
    [
        ("places", "places", "PlaceID", "current_name"),
        ("groups", "people_groups", "GroupID", "group_name"),
        ("equipment", "equipment", "EquipmentID", "common_name"),
    ],
)
def test_a_ui_generic_merge_keeps_the_photos_and_queues_the_record_move(
    ui, kind, entity, field, name_field
):
    st = _Store()
    pr.write_record(_entry(), pr.depicts_from_key(f"{entity}#{P2}", "Two"))
    for pid, name, imgs in ((P1, "One", []), (P2, "Two", [_entry()])):
        st.write_json(
            f"output/{entity}/{pid}.json",
            {
                field: pid,
                name_field: name,
                "event_mentions": [],
                "aliases": [],
                "images": imgs,
            },
        )
    members = [
        {"filename": f"{P1}.json", "name": "One"},
        {"filename": f"{P2}.json", "name": "Two"},
    ]
    assert ui._merge_files(kind, members, 0, st) is None
    survivor = st.read_json(f"output/{entity}/{P1}.json")
    assert [i["sha256"] for i in survivor["images"]] == [SHA]
    assert f"output/{entity}/{P2}.json" not in st.data
    # the Lambda never locks or writes the record (D27): the move is queued for a phase task
    assert [d[field] for d in _read(SHA)["depicts"]] == [P2]
    assert _queued() == [(entity, P2, P1)]
    assert pp.drain()["applied"] == 1
    assert [d[field] for d in _read(SHA)["depicts"]] == [P1]


def test_a_ui_generic_merge_that_cannot_retire_a_secondary_does_not_repoint(
    ui, monkeypatch
):
    st = _Store()
    pr.write_record(_entry(), pr.depicts_from_key(f"places#{P2}", "Two"))
    for pid, name, imgs in ((P1, "One", []), (P2, "Two", [_entry()])):
        st.write_json(
            f"output/places/{pid}.json",
            {
                "PlaceID": pid,
                "current_name": name,
                "event_mentions": [],
                "images": imgs,
            },
        )
    monkeypatch.setattr("src.utils.id_aliases.record", lambda *a, **k: False)
    members = [
        {"filename": f"{P1}.json", "name": "One"},
        {"filename": f"{P2}.json", "name": "Two"},
    ]
    out = ui._merge_files("places", members, 0, st)
    # the only secondary has no stored pointer: it is kept (partial), its photos not repointed
    assert out["statusCode"] == 202 and f"output/places/{P2}.json" in st.data
    assert [d["PlaceID"] for d in _read(SHA)["depicts"]] == [P2]


def _people_store():
    st = _Store()
    st.write_json("output/people/index.json", {})
    for pid, name, fn, imgs in (
        (P1, "Bertram Ramsay", "a.json", []),
        (P2, "Ramsey", "b.json", [_entry()]),
    ):
        st.write_json(
            f"output/people/{fn}",
            {"PersonID": pid, "name": name, "event_mentions": [], "images": imgs},
        )
    return st, [
        {"filename": "a.json", "name": "Bertram Ramsay"},
        {"filename": "b.json", "name": "Ramsey"},
    ]


def test_a_ui_people_merge_queues_the_photo_move_after_the_upload(ui, monkeypatch):
    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P2}", "Ramsey"))
    st, members = _people_store()
    order = []
    real_upload, real_queue = ui._upload_changed, pp.queue_moves
    monkeypatch.setattr(
        ui, "_upload_changed", lambda *a: order.append("upload") or real_upload(*a)
    )
    monkeypatch.setattr(
        ui,
        "queue_moves",
        lambda mv, *a, **k: order.append("queue") or real_queue(mv, *a, **k),
    )
    monkeypatch.setattr(
        pr,
        "_locked",
        lambda *a: (_ for _ in ()).throw(AssertionError("the UI must not lock")),
    )
    assert ui._merge_files("people", members, 0, st) is None
    assert order == ["upload", "queue"]
    assert "output/people/b.json" not in st.data
    assert [d["PersonID"] for d in _read(SHA)["depicts"]] == [P2]
    assert _queued() == [("people", P2, P1)]


def test_the_lambda_people_merge_queues_the_collected_moves_and_never_applies(
    ui, monkeypatch
):
    import src.dedup.merge as merge

    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P2}", "Ramsey"))
    st, members = _people_store()
    order, queued = [], []
    real_upload = ui._upload_changed
    monkeypatch.setattr(
        ui, "_upload_changed", lambda *a: order.append("upload") or real_upload(*a)
    )
    monkeypatch.setattr(
        ui,
        "queue_moves",
        lambda mv, *a, **k: order.append("queue") or queued.append(list(mv)),
    )

    def _never(*a, **k):
        raise AssertionError("the Lambda must not apply photo moves")

    monkeypatch.setattr(merge, "apply_photo_moves", _never)
    monkeypatch.setattr(pr, "repoint", _never)
    monkeypatch.setattr(pr, "repoint_checked", _never)
    assert ui._merge_files("people", members, 0, st) is None
    assert order == ["upload", "queue"]
    ((move,),) = queued
    assert move[:3] == ("people", P2, P1)
    assert [i["sha256"] for i in move[3]] == [SHA]


def test_a_failing_note_move_merges_nothing_and_queues_nothing(ui, monkeypatch):
    """The merge runs on a temp copy first: a failure there (the manifest move note) leaves S3
    and the photo records as they were, and no photo move is queued for a record still stored.
    """
    import src.utils.book_manifest as bm

    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P2}", "Ramsey"))
    st, members = _people_store()
    before = json.dumps(st.data, sort_keys=True)
    queued = []
    monkeypatch.setattr(ui, "queue_moves", lambda mv, *a, **k: queued.append(list(mv)))
    monkeypatch.setattr(
        bm, "note_move", lambda *a: (_ for _ in ()).throw(RuntimeError("manifest"))
    )
    out = ui._merge_files("people", members, 0, st)
    assert out["statusCode"] == 500
    assert json.dumps(st.data, sort_keys=True) == before
    assert queued == []
    assert [d["PersonID"] for d in _read(SHA)["depicts"]] == [P2]


def test_a_ui_people_merge_whose_upload_fails_leaves_the_photo_records_alone(
    ui, monkeypatch
):
    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P2}", "Ramsey"))
    st, members = _people_store()

    def _fail(*a):
        raise OSError("put failed")

    monkeypatch.setattr(ui, "_upload_changed", _fail)
    with pytest.raises(OSError):
        ui._merge_files("people", members, 0, st)
    assert [d["PersonID"] for d in _read(SHA)["depicts"]] == [P2]


def test_a_ui_people_merge_with_a_failing_queue_is_still_a_merge(ui, monkeypatch):
    pr.write_record(_entry(), pr.depicts_from_key(f"people#{P2}", "Ramsey"))
    st, members = _people_store()
    said = []
    monkeypatch.setattr(pp, "observe_error", lambda *a, **k: said.append(a[1]))
    monkeypatch.setattr(pp, "_store", lambda *a: (_ for _ in ()).throw(OSError("x")))
    assert ui._merge_files("people", members, 0, st) is None
    assert "output/people/b.json" not in st.data and said == ["queue_failed"]


# --- caption names: any identifying word, order-free, folded letters ---------------------------------


@pytest.mark.parametrize(
    "text,name",
    [
        (
            "Field Marshal Montgomery of Alamein inspects",
            "Bernard Law Montgomery of Alamein",
        ),
        ("Admiral Yamamoto Isoroku aboard Nagato", "Isoroku Yamamoto"),
        ("Yamamoto Isoroku, 1943", "Isoroku Yamamoto"),
        ("Air Chief Marshal Leigh-Mallory", "Trafford Leigh-Mallory"),
        ("Leigh Mallory at SHAEF", "Trafford Leigh-Mallory"),
        ("Mallory briefs", "Trafford Leigh-Mallory"),
        ("Reichsmarschall Goering in 1940", "Hermann Göring"),
        ("Hermann Göring in 1940", "Hermann Goering"),
        ("Göring and Hess", "Hermann Göring"),
        ("Admiral Raeder", "Erich Raeder Jr."),
        ("Lech Wałęsa", "Wałęsa Lech"),
        ("Gen. Mannerheim", "Carl Gustaf Emil Mannerheim"),
        ("Prof. Strasse", "Max Straße"),
        ("Søren Kierkegaard", "Soren Kierkegaard"),
        ("Dwight Eisenhower", "Dwight D. Eisenhower"),
    ],
)
def test_names_person_accepts_the_names_a_caption_can_give(text, name):
    from src.enrichment.web_photos import names_person

    assert names_person(text, name)


@pytest.mark.parametrize(
    "text,name",
    [
        ("A soldier named Jim", "Jim Smith"),  # a short first name alone
        ("Mr. D. D. Smith", "Dwight D. Eisenhower"),
        ("Ike", "Dwight D. Eisenhower"),
        ("Jr. at work", "John Smith Jr."),  # a suffix is no name
        ("Montgomeryville", "Bernard Montgomery"),  # whole words only
        ("", "Bernard Montgomery"),
        ("anything", ""),
    ],
)
def test_names_person_refuses_what_does_not_name_the_person(text, name):
    from src.enrichment.web_photos import names_person

    assert not names_person(text, name)


# --- a verdict cached before the period flag existed -----------------------------------------------


def test_a_legacy_cached_verdict_without_period_photo_is_unsure_not_a_keyerror(
    monkeypatch,
):
    from src.enrichment import web_photos as wp
    from src.utils import find_pages

    stored = {
        "sha256": SHA,
        "local_path": f"output/photos/files/{SHA[7:]}.jpg",
        "photo_kept": True,
    }
    monkeypatch.setattr(find_pages, "keep_photo", lambda body, ext: stored)
    subject = wp.Subject(
        entity_key=f"people#{P1}",
        text_context="",
        subject="",
        what_counts="",
        person_name="A Dill",
    )
    entry = wp._accepted(
        {"url": "https://x.org/a.jpg", "page_url": "https://x.org/p"},
        b"bytes",
        "jpg",
        "ph",
        {"caption": "c"},
        {"relevant": "yes", "reason": "ok"},  # cached before the flag existed
        subject,
    )
    assert entry["period_photo"] == "unsure" and entry["needs_review"] is True
    assert "unsure" in entry["review_reason"]
    assert _read(SHA)["period_photo"] == "unsure"


# --- repairs ---------------------------------------------------------------------------------------


def test_detaching_period_no_also_takes_the_entity_off_the_photo_record(
    tmp_path, monkeypatch
):
    from scripts import repair_photo_records as rp

    monkeypatch.delenv("S3_BUCKET", raising=False)
    out = tmp_path / "out"
    (out / "people").mkdir(parents=True)
    no = _entry(period_photo="no")
    keep = _entry(sha=SHA2, period_photo="yes", url="https://k.org/k.jpg")
    (out / "people" / "a.json").write_text(
        json.dumps({"PersonID": P1, "name": "A Dill", "images": [no, keep]})
    )
    pr._LOCAL_DIR = out / "photos" / "records"
    pr.write_record(no, pr.depicts_from_key(f"people#{P1}", "A Dill"))
    pr.write_record(keep, pr.depicts_from_key(f"people#{P1}", "A Dill"))
    counts = rp.repair_entities(out, detach_period_no=True)
    assert counts["period_no_detached"] == 1
    assert _read(SHA)["depicts"] == [] and _read(SHA)["needs_review"] is True
    assert [d["PersonID"] for d in _read(SHA2)["depicts"]] == [P1]
    assert [
        i["sha256"]
        for i in json.loads((out / "people" / "a.json").read_text())["images"]
    ] == [SHA2]


def test_the_repair_also_corrects_an_existing_records_source_page(
    tmp_path, monkeypatch
):
    from scripts import repair_photo_records as rp

    monkeypatch.delenv("S3_BUCKET", raising=False)
    out = tmp_path / "out"
    (out / "people").mkdir(parents=True)
    wiki = "https://upload.wikimedia.org/wikipedia/commons/a/ab/Ike.jpg"
    bad = _entry(url=wiki, source_page_url=wiki, page_sha256="sha256:" + "1" * 64)
    (out / "people" / "a.json").write_text(
        json.dumps({"PersonID": P1, "name": "Ike D", "images": [bad]})
    )
    pr._LOCAL_DIR = out / "photos" / "records"
    pr.write_record(bad, pr.depicts_from_key(f"people#{P1}", "Ike D"))
    rp.repair_entities(out)
    rec = _read(SHA)
    assert rec["source_page_url"] == "https://commons.wikimedia.org/wiki/File:Ike.jpg"
    assert rec["page_sha256"] is None and rec["needs_review"] is True
    assert [s["source_page_url"] for s in rec["sources"]] == [rec["source_page_url"]]


def test_the_repair_refuses_s3_at_every_entry_point(tmp_path, monkeypatch):
    from scripts import repair_photo_records as rp

    monkeypatch.setenv("S3_BUCKET", "some-bucket")
    for call in (
        lambda: rp.run(tmp_path),
        lambda: rp.backfill_records(tmp_path),
        lambda: rp.repair_entities(tmp_path),
    ):
        with pytest.raises(rp.S3Refused):
            call()
    monkeypatch.delenv("S3_BUCKET")
    rp.require_local()


# --- book figure copy path stays under the output root; lead image pixel cap --------------------------


def test_a_local_copy_that_leaves_the_output_tree_is_not_linked(tmp_path, monkeypatch):
    from src.extraction import image_person_link as ipl

    said = []
    monkeypatch.setattr(ipl, "observe_warn", lambda *a, **k: said.append(a[1]))
    out = tmp_path / "output"
    (out / "images").mkdir(parents=True)
    f = out / "images" / "i.json"
    for copy in ("../../etc/passwd", "images/../../x.png", "a/../../../y"):
        f.write_text(
            json.dumps({"ImageID": "01HMAGE0000000000000000001", "local_copy": copy})
        )
        got = ipl._figure_fields("u", f, "B", {"license": "pd"})
        assert "local_path" not in got and "sha256" not in got, copy
    assert said.count("local_copy_outside_output") == 3
    f.write_text(
        json.dumps(
            {"ImageID": "01HMAGE0000000000000000001", "local_copy": "/etc/passwd"}
        )
    )
    got = ipl._figure_fields(
        "u", f, "B", {}
    )  # absolute: kept UNDER the root, never the real file
    assert got["local_path"] == "output/etc/passwd" and got["sha256"] is None
    f.write_text(
        json.dumps(
            {
                "ImageID": "01HMAGE0000000000000000001",
                "local_copy": "images/files/x.png",
            }
        )
    )
    assert (
        ipl._figure_fields("u", f, "B", {})["local_path"] == "output/images/files/x.png"
    )


def test_a_given_name_alone_never_names_a_two_word_person():
    from src.enrichment.web_photos import names_person

    assert not names_person("General John at the front", "John Dill")
    assert names_person("Field Marshal Dill in Washington", "John Dill")
    assert names_person("Admiral Yamamoto aboard Nagato", "Yamamoto Isoroku")
    assert names_person("Montgomery of Alamein", "Montgomery of Alamein")


def test_the_dedup_ui_merge_never_applies_photo_moves(tmp_path, monkeypatch):
    """D27: the Lambda's merge only collects moves; apply_photo_moves (record locks) is never
    called on its path, and the handler uses the collect-only merge."""
    import inspect

    from lambda_handlers import dedup_ui_handler as ui
    from src.dedup import merge as m

    monkeypatch.setattr(m, "apply_photo_moves", lambda *a, **k: pytest.fail("applied"))
    people = tmp_path / "people"
    people.mkdir()
    for pid, name, imgs in ((P1, "Bertram H. Ramsay", []), (P2, "Ramsey", [_entry()])):
        rec = {"PersonID": pid, "name": name, "images": imgs, "event_mentions": []}
        (people / f"{name.lower().replace(' ', '_').replace('.', '')}.json").write_text(
            json.dumps(rec)
        )
    plist = [
        {"filename": "bertram_h_ramsay.json", "name": "Bertram H. Ramsay"},
        {"filename": "ramsey.json", "name": "Ramsey"},
    ]
    moves = []
    assert m.do_merge_deferred(people, plist, 0, moves)
    assert [(t, o, n) for t, o, n, _ in moves] == [("people", P2, P1)]
    # the UI's one merge for every entity type is the collect-only merge
    assert "merge_group_deferred" in inspect.getsource(ui._merge_in_temp)
