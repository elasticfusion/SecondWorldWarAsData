"""DRY P2.2 guard: the byte-identical image-entry builder shared by the image->person and
image->place linkers is now _entity_common.build_image_entry. Pin its contract + both delegate.
"""

from src.extraction._entity_common import build_image_entry


def test_build_image_entry_contract():
    e = build_image_entry("http://x/i.jpg", "A caption", "Breakout", "01SS")
    assert e == {
        "url": "http://x/i.jpg",
        "title": "A caption",
        "source": "document:Breakout",
        "SourceSectionID": "01SS",
    }


def test_build_image_entry_no_book_no_section():
    e = build_image_entry("http://x/i.jpg", "c", "", None)
    assert e == {"url": "http://x/i.jpg", "title": "c", "source": "document"}
    assert "SourceSectionID" not in e


def test_caption_capped_300():
    e = build_image_entry("u", "x" * 500, "B", None)
    assert len(e["title"]) == 300


def test_both_linkers_append_through_the_one_owner(tmp_path):
    import json
    from unittest import mock

    from src.extraction import image_person_link, image_place_link

    args = ("http://x/i.jpg", "Omaha Beach", "Cross-Channel", "01ABC")
    with mock.patch(
        "src.extraction._entity_common.append_entity_image", return_value=True
    ) as owner:
        assert image_person_link._append_person_image(tmp_path / "p.json", *args)
        assert image_place_link._append_place_image(tmp_path / "q.json", *args)
    assert [c.args[1] for c in owner.call_args_list] == ["image_person", "image_place"]
    assert not hasattr(image_person_link, "_build_person_image_entry")
    assert not hasattr(image_place_link, "_build_place_image_entry")
    json.dumps(build_image_entry(*args))  # the entry is plain JSON
