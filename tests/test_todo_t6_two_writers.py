"""TODO B 1882 - a record read before a slow call must not be written back from the stale snapshot.
The final write re-reads under the lock and applies only the fields the step owns. Two writers on one
record: both writers' fields survive. Representative per kind of site: the generic enrichment
writer (update_enriched), the image-list appender (append_entity_image), the image contentLocation
setter (image_place_link) and the group member adder (enrich_biographies._add_member_to_group).
"""

import json
import threading
from pathlib import Path

import ulid

from src.enrichment.enrich_write import UpdateResult, update_enriched
from src.extraction import image_place_link as ipl
from src.extraction._entity_common import append_entity_image


def _place(tmp_path: Path) -> Path:
    d = tmp_path / "output" / "places"
    d.mkdir(parents=True)
    p = d / "p0.json"
    p.write_text(
        json.dumps({"PlaceID": str(ulid.new()), "current_name": "Omaha", "aliases": []})
    )
    return p


def _run_parallel(fns):
    barrier = threading.Barrier(len(fns))
    errors = []

    def run(fn):
        try:
            barrier.wait()
            fn()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=run, args=(f,)) for f in fns]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors, errors


def test_update_enriched_keeps_a_change_made_after_the_caller_read_the_record(tmp_path):
    p = _place(tmp_path)
    stale = json.loads(p.read_text())  # the snapshot held across a slow Grok call
    # meanwhile another writer adds a field
    other = json.loads(p.read_text())
    other["aliases"] = ["Omaha Beach"]
    p.write_text(json.dumps(other))

    def mutate(
        rec,
    ):  # this step only owns "wikipedia_url"; it must not restore the stale aliases
        rec["wikipedia_url"] = "https://en.wikipedia.org/wiki/Omaha"

    assert update_enriched(p, "places", mutate) is UpdateResult.WRITTEN
    final = json.loads(p.read_text())
    assert stale["aliases"] == [] and final["aliases"] == ["Omaha Beach"]
    assert final["wikipedia_url"].endswith("Omaha")


def test_concurrent_update_enriched_writers_both_land(tmp_path):
    p = _place(tmp_path)

    def adder(key):
        def go():
            update_enriched(p, "places", lambda rec: rec.update({key: key}))

        return go

    _run_parallel([adder("wikipedia_url"), adder("grokipedia_url")])
    final = json.loads(p.read_text())
    assert (
        final["wikipedia_url"] == "wikipedia_url"
        and final["grokipedia_url"] == "grokipedia_url"
    )


def test_concurrent_image_appends_are_not_lost(tmp_path):
    p = _place(tmp_path)
    urls = [f"https://x.test/{i}.jpg" for i in range(8)]
    _run_parallel(
        [
            (lambda u=u: append_entity_image(p, "image_place", u, "cap", "Book"))
            for u in urls
        ]
    )
    got = {e["url"] for e in json.loads(p.read_text())["images"]}
    assert got == set(urls)


def test_content_location_write_keeps_fields_added_by_another_writer(tmp_path):
    images = tmp_path / "images"
    images.mkdir()
    img_id = str(ulid.new())
    imf = images / f"{img_id}.json"
    url = "https://x.test/terrain.jpg"
    imf.write_text(json.dumps({"ImageID": img_id, "url": url}))
    ipl._IMAGE_URL_INDEX.clear()
    place = _place(tmp_path)
    assert ipl._find_image_record_by_url(images, url) == imf  # snapshot/index taken

    rec = json.loads(
        imf.read_text()
    )  # another step (vision) updates the record afterwards
    rec["caption"] = "added by the vision step"
    imf.write_text(json.dumps(rec))

    assert ipl._set_image_content_location(tmp_path, url, place, "Omaha") is True
    final = json.loads(imf.read_text())
    assert final["caption"] == "added by the vision step"
    assert final["contentLocation"]["name"] == "Omaha"


def test_concurrent_group_member_adds_are_not_lost(tmp_path, monkeypatch):
    from src.extraction import enrich_biographies as eb

    d = tmp_path / "output" / "people_groups"
    d.mkdir(parents=True)
    gf = d / "g.json"
    gf.write_text(
        json.dumps({"GroupID": str(ulid.new()), "name": "1st Infantry Division"})
    )
    monkeypatch.setattr(eb, "load_record", lambda *a, **k: {"x": 1})
    pids = [str(ulid.new()) for _ in range(6)]
    results = []
    _run_parallel(
        [
            (lambda p=p: results.append(eb._add_member_to_group(gf, p, f"N{p}", {})))
            for p in pids
        ]
    )
    members = json.loads(gf.read_text()).get("members", [])
    assert all(results), results
    assert {m["PersonID"] for m in members} == set(pids)
