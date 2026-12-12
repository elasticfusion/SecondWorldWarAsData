"""A citation has ONE BibliographyID in every task and every round (XChannel re-run 2026-12-08).

The id was a random ULID minted on every build while the file name came from the citation, so a
rebuilt record (next batch round) carried a new id and the shared-record upload refused it
(``record_lock.key_collision``, 1,817 copies held on dev). The id is now derived from the hash
that names the file, and a stored record keeps the id it already has.
"""

from pathlib import Path

from src.extraction import bibliography as bib
from src.schemas import ULID_REGEX
from src.utils.deterministic_ids import bibliography_id

PINNED = "3A6F5FPVX4PGX41ZQBZAK1BJ5G"

MATERIAL = {
    "citation": {"title": "Utah Beach to Cherbourg", "author": "Historical Division"},
    "availability": "public",
}


def _hash(material):
    title = bib._derive_bib_title(material.get("citation") or {}, material)
    return bib._bib_hash(bib._match_keys(material, title))


def test_rebuilding_an_entry_gives_the_same_id_and_it_matches_the_file_name():
    a = bib._build_bib_entry(dict(MATERIAL))
    b = bib._build_bib_entry(dict(MATERIAL))
    assert a["BibliographyID"] == b["BibliographyID"]
    assert ULID_REGEX.match(a["BibliographyID"])
    assert a["BibliographyID"] == bibliography_id(_hash(MATERIAL))


def test_different_citations_get_different_ids():
    other = {"citation": {"title": "Omaha Beachhead"}}
    assert (
        bib._build_bib_entry(dict(MATERIAL))["BibliographyID"]
        != bib._build_bib_entry(other)["BibliographyID"]
    )


def test_bibliography_id_is_pinned():
    # changing the derivation re-keys every stored record: this pin makes that a visible decision
    assert bibliography_id("0123456789abcdef") == PINNED
    assert bibliography_id("fedcba9876543210") != PINNED


def _rec(bid, verbatim):
    return {
        "BibliographyID": bid,
        "title": "Utah Beach to Cherbourg",
        "mentions": [
            {"verbatim_reference": verbatim, "book": "B", "chapter": "chapter1"}
        ],
    }


LEGACY = "01HZZZZZZZZZZZZZZZZZZZZZZZ"
SHARD = "01HAAAAAAAAAAAAAAAAAAAAAAA"


def test_a_stored_canonical_record_keeps_its_id_and_absorbs_the_shards():
    h = _hash(MATERIAL)
    canon = f"bib_{h}.json"
    items = [
        (Path(canon), _rec(LEGACY, "x")),
        (Path(f"bib_{h}__task1.json"), _rec(SHARD, "y")),
    ]
    assert bib._survivor_bib_id(canon, items) == LEGACY
    merged = bib._merge_bib_records([d for _f, d in items], LEGACY)
    assert merged["BibliographyID"] == LEGACY
    assert merged["merged_from"] == [SHARD]
    assert len(merged["mentions"]) == 2


def test_shards_without_a_canonical_record_take_the_deterministic_id():
    h = _hash(MATERIAL)
    canon = f"bib_{h}.json"
    items = [
        (Path(f"bib_{h}__task1.json"), _rec(LEGACY, "x")),
        (Path(f"bib_{h}__task2.json"), _rec(SHARD, "y")),
    ]
    want = bibliography_id(h)
    assert bib._survivor_bib_id(canon, items) == want
    merged = bib._merge_bib_records([d for _f, d in items], want)
    assert merged["BibliographyID"] == want
    assert merged["merged_from"] == sorted([LEGACY, SHARD])


def test_store_returns_the_same_id_across_rounds(tmp_path):
    first = bib.store_bibliography_entry(tmp_path, dict(MATERIAL), "B", "chapter1")
    for f in tmp_path.glob("bib_*.json"):
        f.unlink()  # the reconcile folded the shard away; the next round writes a new one
    second = bib.store_bibliography_entry(tmp_path, dict(MATERIAL), "B", "chapter2")
    assert first and first == second


def _write(d, name, rec):
    import json

    (d / name).write_text(json.dumps(rec))


def _all(d):
    import json

    return [json.loads(f.read_text()) for f in sorted(d.glob("bib_*.json"))]


def test_reconcile_shards_only_end_to_end(tmp_path):
    h = _hash(MATERIAL)
    _write(tmp_path, f"bib_{h}__task1.json", _rec(LEGACY, "x"))
    _write(tmp_path, f"bib_{h}__task2.json", _rec(SHARD, "y"))
    bib.reconcile_bibliography_dir(tmp_path)
    (rec,) = _all(tmp_path)
    assert rec["BibliographyID"] == bibliography_id(h)
    assert rec["merged_from"] == sorted([LEGACY, SHARD])
    assert (tmp_path / f"bib_{h}.json").exists()


def test_reconcile_keeps_the_canonical_files_id_end_to_end(tmp_path):
    h = _hash(MATERIAL)
    _write(tmp_path, f"bib_{h}.json", _rec(LEGACY, "x"))  # stored, higher id
    _write(tmp_path, f"bib_{h}__task1.json", _rec(SHARD, "y"))  # lower id, a shard
    bib.reconcile_bibliography_dir(tmp_path)
    (rec,) = _all(tmp_path)
    assert rec["BibliographyID"] == LEGACY
    assert rec["merged_from"] == [SHARD]


def test_a_single_shard_keeps_its_id(tmp_path):
    h = _hash(MATERIAL)
    rec = _rec(bibliography_id(h), "x")
    _write(tmp_path, f"bib_{h}__task1.json", rec)
    bib.reconcile_bibliography_dir(tmp_path)
    (out,) = _all(tmp_path)
    assert out["BibliographyID"] == bibliography_id(h)
    assert not out.get("merged_from")


def test_stored_groups_folded_into_a_new_canonical_file_take_its_deterministic_id():
    """A same-footnote fold into a canonical file that does not exist yet: the file gets the id a
    Phase 2 task would derive for it (no later key_collision); the folded ids go to merged_from.
    """
    canon = "bib_0123456789abcdef.json"
    items = [
        (Path("bib_fedcba9876543210.json"), _rec(LEGACY, "x")),
        (Path("bib_0123456789abcdef__task1.json"), _rec(SHARD, "y")),
    ]
    want = bibliography_id("0123456789abcdef")
    assert bib._survivor_bib_id(canon, items) == want
    merged = bib._merge_bib_records([d for _f, d in items], want)
    assert merged["merged_from"] == sorted([LEGACY, SHARD])


# --- the three remaining cases of _survivor_bib_id (review 2026-12-08) -----------------------


def test_a_canonical_name_without_a_hash_keeps_the_merges_sorted_first_id():
    """Rule 3: a legacy canonical name with no 16-hex hash has no deterministic id; the merge then
    keeps its sorted-first id, and the other id goes to merged_from."""
    items = [
        (Path("bib_legacy_slug.json"), _rec(LEGACY, "x")),
        (Path("bib_other_slug.json"), _rec(SHARD, "y")),
    ]
    assert bib._survivor_bib_id("bib_some_title.json", items) is None
    merged = bib._merge_bib_records([d for _f, d in items], None)
    assert merged["BibliographyID"] == SHARD  # "01HA..." sorts before "01HZ..."
    assert merged["merged_from"] == [LEGACY]


def test_a_canonical_record_with_an_invalid_id_takes_the_deterministic_id():
    """Rule 1 only keeps a valid ULID: a malformed stored id falls through to the deterministic id
    of the file's hash (and, not being a ULID, is not listed in merged_from)."""
    h = "0123456789abcdef"
    canon = f"bib_{h}.json"
    items = [
        (Path(canon), _rec("not-a-ulid", "x")),
        (Path(f"bib_{h}__task1.json"), _rec(SHARD, "y")),
    ]
    want = bibliography_id(h)
    assert bib._survivor_bib_id(canon, items) == want
    merged = bib._merge_bib_records([d for _f, d in items], want)
    assert merged["BibliographyID"] == want
    assert merged["merged_from"] == [SHARD]


def test_another_group_folded_into_an_existing_canonical_keeps_the_stored_id():
    """A same-footnote fold into a canonical file that already exists: the stored id stays, and
    the folded group's id goes to merged_from (from there to the id-alias pointers)."""
    canon = "bib_0123456789abcdef.json"
    items = [
        (Path(canon), _rec(LEGACY, "x")),
        (Path("bib_fedcba9876543210.json"), _rec(SHARD, "y")),
    ]
    assert bib._survivor_bib_id(canon, items) == LEGACY
    merged = bib._merge_bib_records([d for _f, d in items], LEGACY)
    assert merged["BibliographyID"] == LEGACY
    assert merged["merged_from"] == [SHARD]
