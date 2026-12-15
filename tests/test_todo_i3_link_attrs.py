"""TODO 1930 (link safety): only the href/src of real tags are links - ``href="..."`` written in
a page's TEXT is neither checked nor stripped, and a quoted value holding ``>`` does not end its tag.
"""

import src.utils.link_safety as ls


def _strip(monkeypatch, page, bad):
    monkeypatch.setattr(ls, "_enabled", lambda: True)
    monkeypatch.setattr(
        ls, "flagged", lambda urls, where: [u for u in urls if u in bad]
    )
    return ls.strip_flagged_links(page, "https://page.example/")


def test_a_link_written_in_text_is_not_a_link(monkeypatch):
    page = '<p>write it as  href="https://evil.example/x" in a tag</p>'
    out, removed = _strip(monkeypatch, page, {"https://evil.example/x"})
    assert out == page and removed == 0


def test_a_real_flagged_link_is_still_stripped_and_its_text_kept(monkeypatch):
    page = '<p><a href="https://evil.example/x">evil</a> and <a href="https://ok.example/">ok</a></p>'
    out, removed = _strip(monkeypatch, page, {"https://evil.example/x"})
    assert removed == 1
    assert "<a>evil</a>" in out and 'href="https://ok.example/"' in out


def test_a_gt_in_a_quoted_value_does_not_end_the_tag(monkeypatch):
    page = '<a title="1 > 0" href="https://evil.example/x">e</a>'
    out, removed = _strip(monkeypatch, page, {"https://evil.example/x"})
    assert removed == 1 and "evil.example" not in out


def test_only_tag_attributes_are_counted_toward_the_cap():
    page = '<p>href="https://a.example/"</p><img src="https://b.example/i.png">'
    assert [m.group(2) for m in ls._link_attrs(page)] == ["https://b.example/i.png"]
