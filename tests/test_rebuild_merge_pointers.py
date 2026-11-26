"""scripts/rebuild_merge_pointers (slice C3): pointers for pre-2026-11-23 Review UI merges come only
from the UI's own snapshot, with one survivor whose id is unchanged; anything else is for review.
"""

import json

import pytest

import scripts.rebuild_merge_pointers as R
from src.dedup import merge as M

A, B, C = (f"01M0000000000000000000000{i}" for i in "ABC")
SNAP = "dedup/history/1794872437846"  # 2026-11-16 23:40 UTC


class Store:
    def __init__(self, data):
        self.data = {k: json.loads(json.dumps(v)) for k, v in data.items()}

    def read_json(self, k):
        if k not in self.data:
            raise KeyError(k)
        return json.loads(json.dumps(self.data[k]))

    def exists(self, k):
        return k in self.data

    def list_files(self, prefix, pattern="*.json"):
        return sorted(
            k for k in self.data if k.startswith(prefix + "/") and k.endswith(pattern)
        )


def _merge(files, stamp=SNAP, kind="people"):
    data = {
        f"{stamp}/manifest.json": {
            "entity_type": kind,
            "prefix": f"output/{kind}",
            "files": [f for f, _ in files],
            "timestamp": stamp.rsplit("/", 1)[1],
        }
    }
    for fn, rec in files:
        data[f"{stamp}/{kind}/{fn}"] = rec
    return data


def _p(i, name):
    return {"PersonID": i, "name": name}


MONTY = [
    ("bernard l montgomery.json", _p(A, "Bernard L Montgomery")),
    ("bernard montgomery.json", _p(B, "Bernard Montgomery")),
    ("montgomery.json", _p(C, "Montgomery")),
]


def test_the_merged_away_ids_point_to_the_one_survivor():
    st = Store({**_merge(MONTY), "output/people/bernard l montgomery.json": _p(A, "x")})
    rep = R.build_report(st, "2026-11-16", "2026-11-23")
    assert {(p["old_id"], p["survivor_id"]) for p in rep["pointers"]} == {
        (B, A),
        (C, A),
    }
    assert rep["review"] == []
    assert rep["alias_candidates"] == {
        "people/bernard l montgomery.json": ["Bernard Montgomery", "Montgomery"]
    }


@pytest.mark.parametrize(
    "current, why",
    [
        ({}, "0 of the group"),
        (
            {
                "output/people/bernard l montgomery.json": _p(A, "x"),
                "output/people/montgomery.json": _p(C, "x"),
            },
            "2 of the group",
        ),
        ({"output/people/bernard l montgomery.json": _p(B, "x")}, "different PersonID"),
    ],
)
def test_a_snapshot_that_does_not_prove_one_survivor_gives_no_pointer(current, why):
    rep = R.build_report(
        Store({**_merge(MONTY), **current}), "2026-11-16", "2026-11-23"
    )
    assert rep["pointers"] == [] and why in rep["review"][0]["reason"]


def test_a_snapshot_outside_the_window_or_of_one_record_is_left_alone():
    late = _merge(MONTY, stamp="dedup/history/1795500000000")  # after 2026-11-23
    one = _merge(MONTY[:1], stamp="dedup/history/1794872500000")
    st = Store({**late, **one, "output/people/bernard l montgomery.json": _p(A, "x")})
    rep = R.build_report(st, "2026-11-16", "2026-11-23")
    assert rep["pointers"] == [] and rep["review"] == []
    assert len(rep["skipped"]) == 1


def test_a_units_merge_names_the_pointer_by_its_directory():
    files = [
        ("a.json", {"GroupID": A, "group_name": "CCB"}),
        ("b.json", {"GroupID": B}),
    ]
    st = Store(
        {**_merge(files, kind="groups"), "output/people_groups/a.json": files[0][1]}
    )
    [ptr] = R.build_report(st, "2026-11-16", "2026-11-23")["pointers"]
    assert ptr["entity"] == "people_groups" and ptr["survivor_name"] == "CCB"


def test_apply_stores_each_pointer_with_its_source(monkeypatch):
    calls = []
    monkeypatch.setattr(
        M,
        "store_merge_pointer",
        lambda e, o, s, src: calls.append((e, o, s, src)) or o != C,
    )
    ptrs = [
        {"entity": "people", "old_id": B, "survivor_id": A},
        {"entity": "people", "old_id": C, "survivor_id": A},
    ]
    assert R.apply(ptrs) == {"stored": 1, "failed": 1}
    assert calls[0] == ("people", B, A, "rebuild-c3")


def test_store_merge_pointer_passes_the_source(monkeypatch):
    from src.utils import id_aliases

    seen = []
    monkeypatch.setattr(id_aliases, "record", lambda *a: seen.append(a) or True)
    assert M.store_merge_pointer("people", B, A, "rebuild-c3")
    assert seen == [("people", B, A, "rebuild-c3")]


def test_main_needs_a_bucket(monkeypatch, caplog):
    monkeypatch.delenv("S3_BUCKET", raising=False)
    assert R.main([]) == 2
    assert "merge_pointers.no_bucket" in caplog.text
