"""§1.0d CRITICAL path 3: the Lambda dedup-UI merge must rebase event sub-event refs.
Previously _merge_generic_files rebased NOTHING (every human-approved places/groups/equipment
merge orphaned all refs to the merged-away entity), and _merge_people_files ran do_merge on a
people-only tmpdir whose update_event_refs found no event files (so people merges didn't rebase
either). These tests drive the handler's merge functions against an in-memory storage and assert
the event corpus is repointed old -> primary.
"""

import json

import pytest

import lambda_handlers.dedup_ui_handler as ui


class FakeStorage:
    """In-memory storage modelling the dedup-UI handler's S3Storage, which is constructed with
    an EMPTY prefix (lambda_handlers/dedup_ui_handler.py builds S3Storage(bucket, region)). So
    every key is a full 'output/...' path, list_files returns those full keys unchanged, and it
    is RECURSIVE (S3 prefix listing), matching production. (The old version modelled a
    prefix='output' storage the handler never builds, which hid a real prefix bug.)"""

    def __init__(self):
        self.data = {}

    def read_json(self, path):
        if path not in self.data:
            raise KeyError(path)
        return json.loads(json.dumps(self.data[path]))  # deep copy

    def write_json(self, path, data):
        self.data[path] = json.loads(json.dumps(data))

    def write_bytes(self, path, data):
        self.data[path] = data

    def delete(self, path):
        self.data.pop(path, None)

    def exists(self, path):
        return path in self.data

    def list_files(self, prefix, pattern="*.json"):
        from fnmatch import fnmatch

        pre = prefix.rstrip("/") + "/"
        out = []
        for k in self.data:
            if not k.startswith(pre):
                continue
            if fnmatch(k.split("/")[-1], pattern):
                out.append(k)  # full key, empty-prefix storage
        return sorted(out)


@pytest.fixture(autouse=True)
def _no_manifest(monkeypatch):
    # _append_to_manifest hits AWS — stub it out.
    monkeypatch.setattr(ui, "_append_to_manifest", lambda keys: None)


PRIM = "01HX7YZABCDEFGHJKMNPQRSTBA"
SEC = "01HX7YZABCDEFGHJKMNPQRSTBB"


def _event(ref_key, ids):
    return {
        "Event": {
            "EventID": "01HX7YZABCDEFGHJKMNPQRSTBE",
            "Sub-events": [
                {"Sub-eventID": "01HX7YZABCDEFGHJKMNPQRSTBF", ref_key: list(ids)}
            ],
        }
    }


def test_ui_generic_place_merge_rebases_event_refs():
    st = FakeStorage()
    st.write_json(
        "output/places/p1.json",
        {"PlaceID": PRIM, "name": "P1", "event_mentions": [], "aliases": []},
    )
    st.write_json(
        "output/places/p2.json",
        {"PlaceID": SEC, "name": "P2", "event_mentions": []},
    )
    st.write_json("output/content/book1/ch01-event.json", _event("places", [SEC, "X"]))

    ui._merge_files(
        "places",
        [{"filename": "p1.json", "name": "P1"}, {"filename": "p2.json", "name": "P2"}],
        0,
        st,
    )

    ev = st.read_json("output/content/book1/ch01-event.json")
    refs = ev["Event"]["Sub-events"][0]["places"]
    assert PRIM in refs and SEC not in refs and "X" in refs
    assert "output/places/p2.json" not in st.data  # secondary deleted


def test_ui_group_merge_uses_groupid_and_rebases_groups_array():
    st = FakeStorage()
    st.write_json(
        "output/people_groups/g1.json",
        {"GroupID": PRIM, "group_name": "G1", "event_mentions": [], "aliases": []},
    )
    st.write_json(
        "output/people_groups/g2.json",
        {"GroupID": SEC, "group_name": "G2", "event_mentions": []},
    )
    st.write_json("output/content/book1/ch01-event.json", _event("peoplegroups", [SEC]))

    ui._merge_files(
        "groups",
        [{"filename": "g1.json", "name": "G1"}, {"filename": "g2.json", "name": "G2"}],
        0,
        st,
    )

    ev = st.read_json("output/content/book1/ch01-event.json")
    # Group refs live under the on-disk "peoplegroups" sub-event key.
    assert ev["Event"]["Sub-events"][0]["peoplegroups"] == [PRIM]


def test_ui_people_merge_rebases_people_array():
    st = FakeStorage()
    st.write_json(
        "output/people/a.json", {"PersonID": PRIM, "name": "A", "event_mentions": []}
    )
    st.write_json(
        "output/people/b.json", {"PersonID": SEC, "name": "A.", "event_mentions": []}
    )
    st.write_json("output/people/index.json", {})
    st.write_json("output/content/book1/ch01-event.json", _event("people", [SEC]))

    err = ui._merge_files(
        "people",
        [{"filename": "a.json", "name": "A"}, {"filename": "b.json", "name": "A."}],
        0,
        st,
    )
    assert err is None

    ev = st.read_json("output/content/book1/ch01-event.json")
    assert ev["Event"]["Sub-events"][0]["people"] == [PRIM]
    assert "output/people/b.json" not in st.data


def test_ui_generic_merge_carries_the_other_fields_and_says_conflicts(caplog):
    """M-D: the Review UI merge uses field_union (as the ECS dedup does), not mentions only."""
    st = FakeStorage()
    st.write_json(
        "output/places/p1.json",
        {
            "PlaceID": PRIM,
            "current_name": "P1",
            "event_mentions": [],
            "aliases": [],
            "sameAs": ["https://www.wikidata.org/wiki/Q1"],
            "country": "France",
        },
    )
    st.write_json(
        "output/places/p2.json",
        {
            "PlaceID": SEC,
            "current_name": "P1",
            "event_mentions": [],
            "sameAs": ["https://en.wikipedia.org/wiki/P1"],
            "wikipedia_url": "https://en.wikipedia.org/wiki/P1",
            "wikipedia_checked_at": "2026-01-01",
            "place_type": "city",
        },
    )
    with caplog.at_level("INFO", logger="observe"):
        ui._merge_files(
            "places",
            [
                {"filename": "p1.json", "name": "P1"},
                {"filename": "p2.json", "name": "P1"},
            ],
            0,
            st,
        )
    out = st.read_json("output/places/p1.json")
    assert out["sameAs"] == [
        "https://www.wikidata.org/wiki/Q1",
        "https://en.wikipedia.org/wiki/P1",
    ]
    assert out["wikipedia_url"] and out["wikipedia_checked_at"] == "2026-01-01"
    assert out["place_type"] == "city" and out["country"] == "France"
    assert "output/places/p2.json" not in st.data


def test_ui_generic_merge_says_where_a_conflicting_value_is_kept(caplog):
    st = FakeStorage()
    st.write_json(
        "output/places/p1.json",
        {
            "PlaceID": PRIM,
            "current_name": "P1",
            "event_mentions": [],
            "country": "France",
        },
    )
    st.write_json(
        "output/places/p2.json",
        {
            "PlaceID": SEC,
            "current_name": "P1",
            "event_mentions": [],
            "country": "Germany",
        },
    )
    with caplog.at_level("INFO", logger="observe"):
        ui._merge_files(
            "places",
            [
                {"filename": "p1.json", "name": "P1"},
                {"filename": "p2.json", "name": "P1"},
            ],
            0,
            st,
        )
    assert st.read_json("output/places/p1.json")["country"] == "France"
    # the conflict note names the backup, and the UI stores that backup on S3 (not only in its
    # temp directory)
    assert "OBSERV dedup.merge_field_conflict" in caplog.text
    assert "country" in caplog.text and "dedup/backups/places/p2.json" in caplog.text
    assert json.loads(st.data["dedup/backups/places/p2.json"])["country"] == "Germany"


def _two_places(st):
    for fn, pid in (("p1.json", PRIM), ("p2.json", SEC)):
        st.write_json(
            f"output/places/{fn}",
            {"PlaceID": pid, "name": fn, "event_mentions": [], "aliases": []},
        )


@pytest.mark.parametrize(
    "members",
    [
        [{"filename": "p1.json"}, {"filename": "p1.json"}],  # secondary == primary
        [{"filename": "p1.json"}, {"filename": "p2.json"}, {"filename": "p2.json"}],
        [{"filename": "p1.json"}, {"filename": " p1.json "}],  # equal once stripped
    ],
)
def test_ui_generic_merge_refuses_a_group_naming_one_file_twice(members):
    st = FakeStorage()
    _two_places(st)
    before = json.dumps(st.data, sort_keys=True)
    out = ui._merge_files("places", members, 0, st)
    assert out["statusCode"] == 422 and "nothing was merged" in out["body"]
    assert json.dumps(st.data, sort_keys=True) == before  # nothing written or deleted


def test_ui_generic_merge_uses_the_stripped_file_name_everywhere():
    st = FakeStorage()
    _two_places(st)
    out = ui._merge_files(
        "places", [{"filename": " p1.json "}, {"filename": " p2.json\n"}], 0, st
    )
    assert out is None or out["statusCode"] in (200, 202)
    assert "output/places/p1.json" in st.data
    assert "output/places/p2.json" not in st.data
    assert not [
        k for k in st.data if k != k.strip()
    ]  # no key written with the raw name


def test_ui_people_download_keeps_the_stripped_name(tmp_path):
    st = FakeStorage()
    st.write_json("output/people/a.json", {"PersonID": PRIM, "name": "A"})
    got = ui._download_members(
        "output/people", [{"filename": " a.json "}], tmp_path, st
    )
    assert got == [{"filename": "a.json"}] and (tmp_path / "a.json").exists()


def test_the_index_upload_keeps_an_entry_another_writer_added_meanwhile(monkeypatch):
    """m3: the merge uploads only its own index changes onto the index as stored NOW."""
    st = FakeStorage()
    st.write_json(
        "output/places/p1.json",
        {"PlaceID": PRIM, "current_name": "P1", "event_mentions": []},
    )
    st.write_json(
        "output/places/p2.json",
        {"PlaceID": SEC, "current_name": "P2", "event_mentions": []},
    )
    st.write_json("output/places/index.json", {"p1": "p1.json", "p2": "p2.json"})
    monkeypatch.setattr(ui, "_upload_backups", lambda *a: True)
    real_upload = ui._upload_changed

    def _upload(storage, prefix, staged):
        # another writer adds a name after the merge staged its copy of the index
        index = storage.read_json("output/places/index.json")
        storage.write_json("output/places/index.json", {**index, "p3": "p3.json"})
        return real_upload(storage, prefix, staged)

    monkeypatch.setattr(ui, "_upload_changed", _upload)
    ui._merge_files(
        "places",
        [{"filename": "p1.json", "name": "P1"}, {"filename": "p2.json", "name": "P2"}],
        0,
        st,
    )
    index = st.read_json("output/places/index.json")
    assert index["p3"] == "p3.json"  # the other writer's entry survived
    assert (
        index.get("p2") != "p2.json"
    )  # the merged-away name no longer leads to its file
