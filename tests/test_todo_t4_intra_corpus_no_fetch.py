"""TODO 5087: the intra-corpus step fetches nothing (it used to bypass ``url_fetch``)."""

import ast
import socket
from pathlib import Path


import src.extraction.intra_corpus as IC

SRC = "https://www.ibiblio.org/hyperwar/USA/USA-E-XChannel/USA-E-XChannel-8.html"
CONTENT = (
    "See [Utah](https://www.ibiblio.org/hyperwar/USA/USA-E-Utah/USA-E-Utah-3.html#page12), "
    "[p](#page329), [ext](https://en.wikipedia.org/wiki/Omaha_Beach)."
)


def test_process_doc_links_makes_no_network_call(monkeypatch):
    import requests
    import urllib.request

    def _boom(*a, **k):
        raise AssertionError("the intra-corpus step must not fetch anything")

    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket.socket, "connect", _boom)
    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    monkeypatch.setattr(requests.sessions.Session, "request", _boom)
    import src.utils.url_fetch as uf

    for name in ("fetch", "fetch_url", "polite_get", "get"):
        if hasattr(uf, name):
            monkeypatch.setattr(uf, name, _boom)

    out = IC.process_doc_links(
        CONTENT,
        SRC,
        "XChannel",
        book_to_section={"xchannel": "01HXSEC000000000000000000A"},
    )
    assert (
        out["error"] is False
    )  # nothing raised inside (an AssertionError would be caught as one)
    assert out["cited"] == 1 and out["anchors"] == 1  # the links were still indexed
    assert len(out["edges"]) == 2


def test_module_imports_no_http_client_or_fetcher():
    tree = ast.parse(Path(IC.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    banned = ("requests", "urllib.request", "http.client", "httpx", "aiohttp", "boto3")
    assert not [m for m in imported if m.split(".")[0] in banned or m in banned]
    assert not [m for m in imported if "url_fetch" in m or "fetch_review" in m]
    assert not [n for n in dir(IC) if n in ("fetch_url", "_fetch", "upload_cited_page")]
