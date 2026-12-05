"""WD3: name-key normaliser, image-person surname fallback, title-membership derivation."""

import json
from pathlib import Path

from src.extraction import image_person_link as IPL
from src.extraction.title_memberships import derive_title_memberships as derive
from src.utils import observe
from src.utils.text_utils import (
    normalize_name,
    normalize_name_ascii,
    require_name_key,
    transliterate,
)


def test_latin_keys_unchanged():
    assert normalize_name("Döllmann") == "dollmann"
    assert normalize_name("Dönitz") == "donitz"
    assert normalize_name("  O'Neil,  J. ") == "oneil j"
    assert normalize_name_ascii("Dönitz") == "doenitz"  # match key keeps ö -> oe


def test_non_latin_never_empty_and_distinct():
    assert normalize_name("Жуков") == "жуков"
    assert normalize_name("ジューコフ") == "ジューコフ"
    assert normalize_name("Жуков") != normalize_name("Конев")
    assert normalize_name_ascii("ジューコフ") == "ジューコフ"


def test_cyrillic_transliteration():
    assert transliterate("Жуков") == "Zhukov"
    assert normalize_name_ascii("Щербаков") == "shcherbakov"


def test_all_punctuation_is_empty_and_alerts(monkeypatch):
    assert normalize_name("..., ''") == ""
    seen = []
    monkeypatch.setattr(
        observe, "observe_warn_counted", lambda *a, **k: seen.append((a, k))
    )
    assert require_name_key("...", "people", "person") == ""
    assert seen and seen[0][0][1] == "empty_name_key" and seen[0][1]["note"]
    assert require_name_key("Жуков", "people", "person") == "жуков"


def _people(tmp_path: Path, recs):
    for i, r in enumerate(recs):
        (tmp_path / f"p{i}.json").write_text(json.dumps(r), encoding="utf-8")
    return IPL._build_people_index(tmp_path)


def test_multi_token_caption_needs_full_name(tmp_path):
    full, sur = _people(tmp_path, [{"name": "Omar Bradley", "PersonID": "A"}])
    assert IPL._resolve_person_file("Bradley", full, sur).name == "p0.json"
    assert IPL._resolve_person_file("Omar Bradley", full, sur).name == "p0.json"
    assert IPL._resolve_person_file("John Bradley", full, sur) is None


def test_same_person_duplicates_not_ambiguous(tmp_path):
    full, sur = _people(
        tmp_path,
        [
            {"name": "Omar Bradley", "PersonID": "A"},
            {"name": "Omar Bradley", "PersonID": "A"},
        ],
    )
    assert IPL._resolve_person_file("Bradley", full, sur) is not None
    assert IPL._resolve_person_file("Omar Bradley", full, sur) is not None


def test_distinct_people_same_surname_ambiguous(tmp_path):
    full, sur = _people(
        tmp_path,
        [
            {"name": "Omar Bradley", "PersonID": "A"},
            {"name": "John Bradley", "PersonID": "B"},
        ],
    )
    assert IPL._resolve_person_file("Bradley", full, sur) is None
    assert IPL._resolve_person_file("John Bradley", full, sur).name == "p1.json"


def groups(person):
    return [(a["group"], a["group_kind"]) for a in derive(person)]


def test_west_virginia_democrat():
    p = {"name": "Senator Jennings Randolph (D-WV)"}
    assert groups(p) == [
        ("Senate", "legislature"),
        ("West Virginia", "state"),
        ("Democratic Party", "party"),
    ]
    p = {"name": "Senator from West Virginia, Democrat of West Virginia"}
    got = groups(p)
    assert ("West Virginia", "state") in got and ("Virginia", "state") not in got
    assert ("Democratic Party", "party") in got


def test_biography_prose_gives_nothing():
    bio = "Born in Washington, ca. 1944, in a democratic government of Virginia, OK."
    p = {"name": "John Smith", "biographical_profile": {"biographical_details": bio}}
    assert derive(p) == []


def test_bare_abbreviations_ignored():
    assert derive({"name": "Ca. 1944 ok ma pa"}) == []


def test_governor_names_body_or_skips(monkeypatch):
    assert groups({"name": "Governor of Georgia"}) == [
        ("Government of Georgia", "executive"),
        ("Georgia", "state"),
    ]
    seen = []
    monkeypatch.setattr(observe, "observe_warn_counted", lambda *a, **k: seen.append(k))
    assert derive({"name": "Governor Smith"}) == []
    assert seen and seen[0]["note"]
    assert groups({"name": "Secretary of the Navy Knox"}) == [
        ("Department of the Navy", "executive")
    ]


def test_deterministic_and_no_empty_groups():
    p = {
        "name": "Senator Jones",
        "biographical_profile": {"aliases": ["(R-NJ)", "from Ohio"]},
    }
    runs = [derive(p) for _ in range(5)]
    assert all(r == runs[0] for r in runs)
    assert all(a["group"] for r in runs for a in r)
    assert ("New Jersey", "state") in groups(p)


def test_modifier_letters_and_fullwidth_keep_old_latin_keys():
    from src.utils.text_utils import normalize_name

    assert normalize_name("Muʿammar al-Qaddafi") == "muammar al-qaddafi"
    assert normalize_name("Abd al-ʿAziz") == "abd al-aziz"
    assert normalize_name("Hawaiʻi Kai") == "hawaii kai"
    assert normalize_name("ＪＯＨＮ Smith") == "john smith"
    assert normalize_name("Жуков") == "жуков"
    assert normalize_name("Жуков ʿAli") != ""
