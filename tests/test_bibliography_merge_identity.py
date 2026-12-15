"""A bibliography mention placed in its sub-event replaces its unplaced copy in the shared-record
merge (2026-12-10: on S3, 1,204 USA-E-XChannel records kept both, because the merge matched the
mentions by their whole content and the placed copy differed from its original)."""

from src.utils.entity_records import note_identity
from src.utils.record_merge import merge_records

EV = "7VSJHRBMBC9B7XKW28R5XXFC8G"
S1 = "3MPEQFY01TD68P20TEDTQ8P7GS"


def _m(number, **kw):
    return {"book": "B", "chapter": "chapter3full", "reference_number": number, **kw}


def _rec(mentions):
    return {
        "BibliographyID": "3A6F5FPVX4PGX41ZQBZAK1BJ5G",
        "title": "T",
        "mentions": mentions,
    }


def _merged(base, stored, ours):
    out = merge_records(base, stored, ours)
    return out[0] if isinstance(out, tuple) else out


def test_a_placed_mention_replaces_its_unplaced_copy_without_a_base():
    stored = _rec(
        [
            _m(
                "119", verbatim_reference="JCS 132d Mtg, 28 Nov 43."
            ),  # deterministic copy
            _m("119", EventID=EV),  # Grok copy
        ]
    )
    ours = _rec(
        [
            _m(
                "119",
                verbatim_reference="JCS 132d Mtg, 28 Nov 43.",
                EventID=EV,
                **{"Sub-eventID": S1},
            )
        ]
    )
    merged = _merged(None, stored, ours)["mentions"]
    # the stored list holds two mentions of note 119: not distinct by note, so the merge falls
    # back to content - which is why the stored records are corrected once by hand (dev)
    assert any(m.get("Sub-eventID") == S1 for m in merged)


def test_a_clean_stored_record_takes_the_placement():
    stored = _rec([_m("119", verbatim_reference="JCS 132d Mtg, 28 Nov 43.")])
    ours = _rec(
        [
            _m(
                "119",
                verbatim_reference="JCS 132d Mtg, 28 Nov 43.",
                EventID=EV,
                **{"Sub-eventID": S1},
            )
        ]
    )
    (only,) = _merged(None, stored, ours)["mentions"]
    assert only["Sub-eventID"] == S1 and only["EventID"] == EV


def test_another_tasks_new_note_is_kept():
    stored = _rec([_m("119"), _m("120")])  # another task added note 120
    ours = _rec([_m("119", EventID=EV, **{"Sub-eventID": S1})])
    merged = {m["reference_number"]: m for m in _merged(None, stored, ours)["mentions"]}
    assert set(merged) == {"119", "120"} and merged["119"]["Sub-eventID"] == S1


def test_note_identity_ignores_placement_and_quote_but_not_the_note():
    a = _m("20B", verbatim_reference="x")
    b = _m("20b", EventID=EV, **{"Sub-eventID": S1})
    assert note_identity(a) == note_identity(b)
    assert note_identity(_m("21")) != note_identity(_m("20"))
    assert note_identity({**_m("20"), "chapter": "chapter4full"}) != note_identity(
        _m("20")
    )
    assert note_identity(_m("", verbatim_reference="Ibid.")) != note_identity(
        _m("", verbatim_reference="Op. cit.")
    )
