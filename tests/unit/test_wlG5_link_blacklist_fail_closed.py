"""An unreadable licence blacklist queues NO links (fail closed), never an empty blacklist."""

from unittest import mock

from src.extraction import link_assets


def test_unreadable_blacklist_queues_nothing(monkeypatch):
    from src.enrichment import source_retrieval

    monkeypatch.setattr(
        source_retrieval, "load_blacklist", mock.Mock(side_effect=OSError)
    )
    judged = mock.Mock()
    monkeypatch.setattr("src.extraction.link_relevancy.should_enqueue_link", judged)
    html = '<a href="https://example.org/doc">a report</a>'
    summary = link_assets.enqueue_doc_links(
        html, "https://www.ibiblio.org/hyperwar/x.html", "bk"
    )
    assert summary["failed"] == 1 and summary["enqueued"] == 0
    judged.assert_not_called()
