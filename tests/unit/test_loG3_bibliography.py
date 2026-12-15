"""Group G3: bibliography shard concurrency, reconcile guard, notes reading, alt_title identity."""

import json
import threading


from src.extraction import bibliography as bib
from src.extraction import supplemental_advanced as sup
from src.utils import request_identity as ri


def _material(n: int) -> dict:
    return {
        "citation": {"title": "Report of Operations", "author": ["Smith"]},
        "reference_type": "footnote",
        "reference_number": str(n),
        "verbatim_reference": f"Rpt of Opns, note {n}",
    }


def test_concurrent_appends_to_one_shard_both_survive(tmp_path):
    bib_dir = tmp_path / "bibliography"
    bib.store_bibliography_entry(bib_dir, _material(0), "Book_A", "chapter1")
    n = 8
    barrier = threading.Barrier(n)
    ids = []

    def work(i):
        barrier.wait()
        ids.append(
            bib.store_bibliography_entry(
                bib_dir, _material(i + 1), "Book_A", "chapter1"
            )
        )

    ts = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    files = list(bib_dir.glob("bib_*.json"))
    assert len(files) == 1
    mentions = json.loads(files[0].read_text())["mentions"]
    assert sorted(m["reference_number"] for m in mentions) == sorted(
        str(i) for i in range(n + 1)
    )
    assert all(ids) and len(set(ids)) == 1


def test_collect_parsed_notes_skips_non_object_json_with_alert(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        bib, "observe_warn_counted", lambda *a, **k: seen.append((a, k)) or 1
    )
    for name, body in (("l.json", "[1, 2]"), ("s.json", '"x"'), ("n.json", "5")):
        p = tmp_path / name
        p.write_text(body)
        assert bib.collect_parsed_notes(p) is None
    assert len(seen) == 3 and all("note" in k for _a, k in seen)


def test_collect_parsed_notes_ignores_scalar_note_lists(tmp_path):
    p = tmp_path / "p.json"
    p.write_text(json.dumps({"footnotes": "oops", "endnotes": [{"text": "a"}, 3]}))
    notes = bib.collect_parsed_notes(p)
    assert [n["_ref_type"] for n in notes] == ["endnote"]


def test_merge_review_is_written_atomically(tmp_path, monkeypatch):
    calls = []
    import src.utils.file_lock as fl

    real = fl.atomic_write_bytes
    monkeypatch.setattr(
        fl, "atomic_write_bytes", lambda p, b: (calls.append(p), real(p, b))[1]
    )
    bib_dir = tmp_path / "bibliography"
    bib_dir.mkdir()
    bib._write_merge_review(bib_dir, [{"a": 1}])
    path = bib.merge_review_path(bib_dir)
    assert calls == [path]
    assert json.loads(path.read_text()) == {"pairs": [{"a": 1}]}


def test_reconcile_survives_a_failing_grouping_pass_with_an_alert(
    tmp_path, monkeypatch
):
    bib_dir = tmp_path / "bibliography"
    bib.store_bibliography_entry(bib_dir, _material(1), "Book_A", "chapter1")
    errors = []
    monkeypatch.setattr(bib, "observe_error", lambda *a, **k: errors.append((a, k)))

    def boom(*_a, **_k):
        raise ValueError("bad record")

    monkeypatch.setattr(bib, "_near_title_candidates", boom)
    monkeypatch.setattr(bib, "_verbatim_collapse_groups", boom)
    monkeypatch.setattr(bib, "_exact_title_collapse_groups", boom)
    bib.reconcile_bibliography_dir(bib_dir)  # does not raise
    steps = {k["step"] for _a, k in errors if _a[1] == "reconcile_grouping_failed"}
    assert steps == {
        "exact_title_collapse",
        "near_title_candidates",
        "verbatim_collapse",
    }
    assert all(k.get("note") for _a, k in errors)
    assert list(bib_dir.glob("bib_*.json"))  # nothing lost


def test_alt_title_request_is_declared_unbound_and_sent_as_is():
    # about a work cited by many books and free text: no BookID, no echo (as bibliography_verify)
    assert not ri.is_request_bound("bibliography_alt_title")
    assert not ri.is_bound("bibliography_alt_title", "Book_A")
    sent = {}

    class G:
        def chat_completion(self, **kw):
            sent.update(kw)
            return ' "Report of Operations" '

    assert sup._call_alt_title_expansion(G(), "Rpt of Opns") == "Report of Operations"
    assert sent["cache_type"] == "bibliography_alt_title"
    assert "BookID" not in sent["prompt"]
