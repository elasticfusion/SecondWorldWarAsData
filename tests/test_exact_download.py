"""D37-4: an exact match is downloaded and kept; 25 pages (or ~75,000 characters) or fewer is
ingested at once, a larger one waits for the operator."""

import io
import json
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import boto3
import pytest
from moto import mock_aws

from src.enrichment import exact_download as ed

BIB = "01HX7YZABCDEFGHJKMNPQRSTVW"
ENTRY = {
    "BibliographyID": BIB,
    "citation": {"title": "The Battle of the Bulge", "author": "Hugh M. Cole"},
    "search_status": "resolved",
    "source_metadata": {
        "findings": [
            {
                "url": "https://archive.org/details/x2",
                "source": "archive_org",
                "verified_by": "exact_match",
                "matched": {"title": "The Battle of the Bulge", "year": "1965"},
            }
        ]
    },
}


def _entry(**finding):
    e = json.loads(json.dumps(ENTRY))
    e["source_metadata"]["findings"][0].update(finding)
    return e


def _epub(chars: int) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr(
            "OEBPS/ch1.xhtml", "<html><body><p>" + "x" * chars + "</p></body></html>"
        )
    return buf.getvalue()


def _pdf(pages: int) -> bytes:
    import fitz

    doc = fitz.open()
    for _ in range(pages):
        doc.new_page()
    return doc.tobytes()


# ---------------- naming, picking, checking ----------------


def test_the_slug_is_readable_and_unique():
    got = ed.slug(ENTRY, ENTRY["source_metadata"]["findings"][0])
    assert got == "The_Battle_of_the_Bulge_Cole_1965_ia-x2_f13c2f"
    nara = {"url": "https://catalog.archives.gov/id/123", "source": "nara_catalog",
            "matched": {"title": "Unit Journal, 3rd Armored Div."}}  # fmt: skip
    assert re.fullmatch(
        r"Unit_Journal_3rd_Armored_Div_naid123_[0-9a-f]{6}",
        ed.slug({"citation": {}}, nara),
    )
    pg = {
        "url": "https://www.gutenberg.org/ebooks/7",
        "source": "gutenberg",
        "matched": {},
    }
    citation = {"title": "Ein Bürger", "author": "Müller, A."}
    assert re.fullmatch(
        r"Ein_Burger_Muller_pg7_[0-9a-f]{6}", ed.slug({"citation": citation}, pg)
    )
    other = dict(
        pg, url="https://www.gutenberg.org/ebooks/70"
    )  # same title, another ebook
    assert ed.slug({"citation": citation}, pg) != ed.slug({"citation": citation}, other)


def test_the_archive_file_is_the_items_own_public_epub_then_pdf(monkeypatch):
    meta = {
        "archive_org_access": "download",
        "epub_url": "https://archive.org/download/x2/x2.epub",
        "pdf_url": "https://archive.org/download/x2/x2.pdf",
    }
    monkeypatch.setattr(
        "src.extraction.supplemental_search.fetch_archive_org_metadata", lambda i: meta
    )
    finding = ENTRY["source_metadata"]["findings"][0]
    assert ed.file_url(finding) == ("https://archive.org/download/x2/x2.epub", "epub")
    meta["epub_url"] = (
        "https://archive.org/download/OTHER/x.epub"  # another item's file
    )
    assert ed.file_url(finding) == ("https://archive.org/download/x2/x2.pdf", "pdf")
    meta["archive_org_access"] = "borrow"
    assert ed.file_url(finding) == ("", "")
    gut = {"url": "https://www.gutenberg.org/ebooks/7", "source": "gutenberg"}
    assert ed.file_url(gut) == (
        "https://www.gutenberg.org/ebooks/7.epub3.images",
        "epub",
    )


def test_a_file_must_be_what_it_claims(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(_pdf(1))
    ed.check_format(p, "pdf")
    p.write_bytes(_epub(10))
    ed.check_format(p, "epub")
    for body, fmt in (
        (b"<html>", "pdf"),
        (b"PK\x03\x04junk", "epub"),
        (_pdf(1), "epub"),
    ):
        p.write_bytes(body)
        with pytest.raises(ed.Refused):
            ed.check_format(p, fmt)


def test_the_size_is_measured_in_a_child_process(tmp_path):
    p = tmp_path / "f.pdf"
    p.write_bytes(_pdf(3))
    assert ed.measure(p, "pdf") == {"pages": 3}
    p.write_bytes(_epub(1000))
    assert ed.measure(p, "epub") == {"chars": 1000}
    p.write_bytes(b"%PDF-1.4 broken")
    with pytest.raises(ed.Refused):
        ed.measure(p, "pdf")


@pytest.mark.parametrize(
    "size,ok",
    [({"pages": 25}, True), ({"pages": 26}, False), ({"pages": 0}, False),
     ({"chars": 75_000}, True), ({"chars": 75_001}, False)],
)  # fmt: skip
def test_25_pages_or_about_the_same_text_is_small(size, ok):
    assert ed.small(size) is ok


# ---------------- downloading ----------------


def _resp(code=200, body=b"", headers=None):
    r = mock.Mock(status_code=code, headers=headers or {})
    r.iter_content = lambda n: [body[i : i + n] for i in range(0, len(body), n)]
    return r


def test_a_download_follows_redirects_on_the_sources_own_hosts(tmp_path, monkeypatch):
    hops = {
        "https://archive.org/download/x2/x2.pdf": _resp(
            302, headers={"Location": "https://ia800.us.archive.org/1/items/x2/x2.pdf"}
        ),
        "https://ia800.us.archive.org/1/items/x2/x2.pdf": _resp(200, b"%PDF-1.4 data"),
    }
    monkeypatch.setattr(ed, "_hop", lambda url, source: hops[url])
    got = ed.fetch(
        "https://archive.org/download/x2/x2.pdf", "archive_org", tmp_path / "f"
    )
    assert got["resolved_url"] == "https://ia800.us.archive.org/1/items/x2/x2.pdf"
    assert got["bytes"] == 13 and (tmp_path / "f").read_bytes() == b"%PDF-1.4 data"


def test_a_hop_off_the_sources_hosts_or_not_https_is_refused():
    for url in ("https://evil.example/x.pdf", "http://archive.org/x.pdf",
                "https://archive.org.evil.example/x"):  # fmt: skip
        with pytest.raises(ed.Refused):
            ed._hop(url, "archive_org")


def test_too_big_gone_and_down(tmp_path, monkeypatch):
    for resp, err in (
        (_resp(200, b"x", {"Content-Length": str(ed.MAX_BYTES + 1)}), ed.Refused),
        (_resp(404), ed.Refused),
        (_resp(503), ed.Unavailable),
    ):
        monkeypatch.setattr(ed, "_hop", lambda url, source, r=resp: r)
        with pytest.raises(err):
            ed.fetch(
                "https://archive.org/download/x/x.pdf", "archive_org", tmp_path / "f"
            )
    monkeypatch.setattr(ed, "_hop", mock.Mock(side_effect=ConnectionError("reset")))
    with pytest.raises(ed.Unavailable):
        ed.fetch("https://archive.org/download/x/x.pdf", "archive_org", tmp_path / "f")


# ---------------- the whole record ----------------


@pytest.fixture
def bucket(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="data")
        yield s3


def _serve(monkeypatch, body: bytes, fmt: str):
    url = f"https://archive.org/download/x2/x2.{fmt}"
    monkeypatch.setattr(ed, "file_url", lambda finding: (url, fmt))

    def fetch(u, source, dest):
        Path(dest).write_bytes(body)
        return {
            "resolved_url": u,
            "bytes": len(body),
            "sha256": "a" * 64,
            "content_type": "",
        }

    monkeypatch.setattr(ed, "fetch", fetch)


def test_a_small_exact_match_is_kept_and_ingested(bucket, monkeypatch):
    _serve(monkeypatch, _pdf(3), "pdf")
    entry = _entry()
    assert ed.download_one(entry, {}, bucket, "data") == "ingested"
    intake = "contentrepository/org-exact-downloads/The_Battle_of_the_Bulge_Cole_1965_ia-x2_f13c2f.pdf"
    assert entry["download_status"] == "downloaded" and entry["download_path"] == intake
    assert entry["availability"] == "local"
    meta = entry["source_metadata"]["download"]
    assert meta["pages"] == 3 and meta["ingested"] is True
    stored = f"source/exact/archive_org/{BIB}/{'a' * 64}.pdf"
    assert meta["stored_key"] == stored
    assert (
        bucket.get_object(Bucket="data", Key=intake)["Body"].read().startswith(b"%PDF")
    )
    prov = json.loads(
        bucket.get_object(
            Bucket="data",
            Key=f"source/exact/archive_org/{BIB}/{'a' * 64}.provenance.json",
        )["Body"].read()
    )
    assert (
        prov["url"].endswith("x2.pdf")
        and prov["exact_match"]["verified_by"] == "exact_match"
    )
    from src.enrichment.local_holdings import is_held_path

    assert is_held_path(entry["download_path"])  # the record holds it now (D7)
    assert ed.download_one(entry, {}, bucket, "data") == "skipped"  # once


def test_a_large_one_is_kept_and_waits_for_the_operator(
    bucket, monkeypatch, queued_finds
):
    _serve(monkeypatch, _epub(80_000), "epub")
    entry = _entry()
    assert ed.download_one(entry, {}, bucket, "data") == "gated"
    assert entry["download_status"] == "gated" and "download_path" not in entry
    meta = entry["source_metadata"]["download"]
    assert meta["chars"] == 80_000 and meta["ingested"] is False
    [item] = queued_finds(ed.PROVIDER)
    assert item["request_params"]["kept_path"] == meta["stored_key"]
    assert "80,000 characters" in item["result_summary"]
    intake = meta["intake_key"]
    assert not ed.exists(bucket, "data", intake)
    assert ed.download_one(entry, {}, bucket, "data") == "waiting"
    ed.submit(bucket, "data", meta["stored_key"], intake)  # the operator approved it
    assert ed.download_one(entry, {}, bucket, "data") == "approved"
    assert entry["download_status"] == "downloaded" and entry["download_path"] == intake


@pytest.mark.parametrize(
    "stored,intake",
    [
        (
            "source/exact/archive_org/../x.pdf",
            "contentrepository/org-exact-downloads/a.pdf",
        ),
        (
            f"source/exact/archive_org/{BIB}/{'a' * 64}.pdf",
            "contentrepository/books/a.pdf",
        ),
        (
            f"source/exact/archive_org/{BIB}/{'a' * 64}.pdf",
            "contentrepository/org-exact-downloads/a.epub",
        ),
    ],
)
def test_submit_takes_only_kept_downloads_to_the_intake(bucket, stored, intake):
    with pytest.raises(ed.Refused):
        ed.submit(bucket, "data", stored, intake)


def test_nara_scans_over_the_limit_are_held_without_downloading(bucket, monkeypatch):
    monkeypatch.setattr(
        "src.enrichment.acquisition_fetchers.nara_digital_objects",
        lambda naid, key: {"object_urls": [f"https://catalog.archives.gov/medialive/{i}.jpg"
                                           for i in range(ed.NARA_MAX_SCANS + 1)]},
    )  # fmt: skip
    monkeypatch.setattr(
        ed, "fetch", mock.Mock(side_effect=AssertionError("downloaded"))
    )
    entry = _entry(
        url="https://catalog.archives.gov/id/123", source="nara_catalog", naId="123"
    )
    assert ed.download_one(entry, {"nara_api_key": "k"}, bucket, "data") == "gated"
    assert entry["source_metadata"]["download"]["pages"] == ed.NARA_MAX_SCANS + 1


def test_nara_scans_are_built_into_one_pdf(bucket, monkeypatch, tmp_path):
    import fitz

    img = fitz.open()
    img.new_page(width=100, height=100)
    png = img[0].get_pixmap().tobytes("png")
    monkeypatch.setattr(
        "src.enrichment.acquisition_fetchers.nara_digital_objects",
        lambda naid, key: {"object_urls": ["https://catalog.archives.gov/medialive/1.png",
                                           "https://catalog.archives.gov/medialive/2.png"]},
    )  # fmt: skip
    monkeypatch.setattr(
        ed,
        "fetch",
        lambda u, s, dest, cap=0: (
            Path(dest).write_bytes(png),
            {"bytes": len(png), "sha256": "a" * 64},
        )[1],
    )
    entry = _entry(
        url="https://catalog.archives.gov/id/123", source="nara_catalog", naId="123"
    )
    assert ed.download_one(entry, {"nara_api_key": "k"}, bucket, "data") == "ingested"
    dl = entry["source_metadata"]["download"]
    assert dl["pages"] == 2
    assert [s["sha256"] for s in dl["scans"]] == ["a" * 64] * 2


def test_the_step_counts_retries_outages_and_alerts_refusals(
    tmp_path, monkeypatch, caplog
):
    from src.utils import service_outage

    service_outage.reset()
    for name, outcome in (
        ("a", ed.Unavailable("down")),
        ("b", ed.Refused("not a PDF")),
    ):
        (tmp_path / f"{name}.json").write_text(
            json.dumps({**_entry(), "BibliographyID": BIB})
        )
    (tmp_path / "c.json").write_text(
        json.dumps({"BibliographyID": BIB})
    )  # no exact match
    outcomes = iter([ed.Unavailable("down"), ed.Refused("not a PDF")])

    def one(entry, config, s3, bucket):
        raise next(outcomes)

    monkeypatch.setattr(ed, "download_one", one)
    monkeypatch.setattr(ed, "_bucket", lambda: (object(), "data"))
    written = {}
    monkeypatch.setattr(
        "src.utils.record_delta.persist_delta",
        lambda f, before, d, scope: written.__setitem__(Path(f).name, d) or True,
    )
    with mock.patch("src.utils.observe.observe_error") as err:
        assert ed.run(tmp_path, {}) == 0
    assert sorted(written) == [
        "a.json",
        "b.json",
    ]  # the outage is stamped (retry in 12 h)
    assert "attempted_at" in written["a.json"]["source_metadata"]["download"]
    assert "download_status" not in written["a.json"]
    assert written["b.json"]["download_status"] == "error"
    assert "not a PDF" in written["b.json"]["source_metadata"]["download"]["error"]
    assert "archive_org" in service_outage.this_run()["failed"]
    assert err.call_args.args[:2] == ("exact_download", "refused")
    service_outage.reset()


def test_the_step_does_nothing_without_a_bucket(tmp_path, monkeypatch):
    monkeypatch.delenv("S3_BUCKET", raising=False)
    assert ed.run(tmp_path, {}) == 0


def test_an_approved_download_is_submitted_as_its_kept_file(bucket):
    from src.enrichment import fetch_review

    stored = f"source/exact/archive_org/{BIB}/{'b' * 64}.pdf"
    bucket.put_object(Bucket="data", Key=stored, Body=b"%PDF-1.4")
    find = {
        "fetch_event_id": "01HX7YZABCDEFGHJKMNPQRSTVX",
        "provider": ed.PROVIDER,
        "request_params": {
            "origin_entity_id": BIB,
            "kept_path": stored,
            "intake_path": "contentrepository/org-exact-downloads/A_Book.pdf",
        },
    }
    result = {"submitted": 0, "source_ids": [], "skipped": 0, "deduped": 0}
    with mock.patch.object(fetch_review, "set_review_status", return_value=True):
        fetch_review._submit_one_find(find, bucket, "data", result)
    assert result["submitted"] == 1
    assert ed.exists(bucket, "data", "contentrepository/org-exact-downloads/A_Book.pdf")
    find["request_params"]["kept_path"] = "output/people/x.json"
    with mock.patch.object(fetch_review, "set_review_status", return_value=True):
        fetch_review._submit_one_find(find, bucket, "data", result)
    assert result["skipped"] == 1


def test_a_download_approval_is_never_rechecked_as_a_page():
    from src.utils import fetch_provenance as fp

    assert ed.PROVIDER in fp.FIND_PROVIDERS and ed.PROVIDER in fp.NOT_PAGES


def test_each_download_is_its_own_book_by_its_intake_key():
    from src.ingestion.book_slug import book_slug, content_slug

    key = f"{ed.INTAKE_PREFIX}The_Battle_of_the_Bulge_Cole_1965_ia-x2_f13c2f.pdf"
    assert (
        book_slug(key)
        == content_slug(key)
        == "The_Battle_of_the_Bulge_Cole_1965_ia-x2_f13c2f"
    )


def test_an_epub_with_a_bomb_for_a_mimetype_is_refused_unread(tmp_path):
    p = tmp_path / "bomb.epub"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("mimetype", b"application/epub+zip" + b" " * 5_000_000)
    with pytest.raises(ed.Refused):
        ed.check_format(p, "epub")


def test_the_measuring_child_gets_no_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "/creds")
    monkeypatch.setenv("GROK_API_KEY", "secret")
    out = ed._child("import os, json; print(json.dumps(sorted(os.environ)))")
    seen = json.loads(out)
    assert not [k for k in seen if k.startswith(("AWS", "GROK", "S3"))]
    with pytest.raises(ed.Refused):  # memory is limited
        ed._child("x = bytearray(4 * 1024**3)")


def test_a_slow_download_is_not_waited_for_forever(tmp_path, monkeypatch):
    monkeypatch.setattr(ed, "DOWNLOAD_SECONDS", -1)
    monkeypatch.setattr(ed, "_hop", lambda url, source: _resp(200, b"x" * 10))
    with pytest.raises(ed.Unavailable, match="too slow"):
        ed.fetch("https://archive.org/download/x/x.pdf", "archive_org", tmp_path / "f")


def test_a_nara_scan_must_be_an_image_by_its_bytes(tmp_path):
    for body, ok in (
        (b"\xff\xd8\xff\xe0", True),
        (b"\x89PNG\r\n\x1a\n", True),
        (b"<html>", False),
        (b"PK\x03\x04", False),
    ):
        p = tmp_path / "s"
        p.write_bytes(body + b"rest")
        if ok:
            ed._check_image(p)
        else:
            with pytest.raises(ed.Refused):
                ed._check_image(p)


def test_a_refused_record_is_not_downloaded_again(bucket, monkeypatch):
    entry = _entry()
    entry["download_status"] = "error"
    monkeypatch.setattr(
        ed, "fetch", mock.Mock(side_effect=AssertionError("downloaded"))
    )
    assert ed.download_one(entry, {}, bucket, "data") == "skipped"


def test_at_most_a_set_number_of_downloads_start_in_a_run(tmp_path, monkeypatch):
    monkeypatch.setattr(ed, "MAX_PER_RUN", 2)
    for i in range(4):
        (tmp_path / f"{i}.json").write_text(json.dumps(_entry()))
    done = []
    monkeypatch.setattr(ed, "_attempt", lambda e, c, s, b: done.append(1) or "ingested")
    monkeypatch.setattr(ed, "_bucket", lambda: (object(), "data"))
    monkeypatch.setattr("src.utils.record_delta.persist_delta", lambda *a, **k: True)
    ed.run(tmp_path, {})
    assert len(done) == 2


def test_an_approval_is_only_for_its_own_records_download(bucket):
    stored = f"source/exact/archive_org/{BIB}/{'b' * 64}.pdf"
    bucket.put_object(Bucket="data", Key=stored, Body=b"%PDF-1.4")
    intake = "contentrepository/org-exact-downloads/A_Book.pdf"
    with pytest.raises(ed.Refused):
        ed.submit(bucket, "data", stored, intake, "01HX7YZABCDEFGHJKMNPQRSTVZ")
    ed.submit(bucket, "data", stored, intake, BIB)
    assert ed.exists(bucket, "data", intake)


def test_an_item_with_no_file_is_looked_at_later_not_an_error(bucket, monkeypatch):
    monkeypatch.setattr(ed, "file_url", lambda finding: ("", ""))
    entry = _entry()
    assert ed.download_one(entry, {}, bucket, "data") == "none"
    assert entry["download_status"] == "skipped"
    assert entry["source_metadata"]["download"]["reason"]
    assert ed.download_one(entry, {}, bucket, "data") == "skipped"  # not for 90 days
    entry["source_metadata"]["download"]["checked_at"] -= ed.RECHECK_DAYS * 86400 + 1
    monkeypatch.setattr(ed, "file_url", mock.Mock(side_effect=ed.Unavailable("down")))
    with pytest.raises(ed.Unavailable):
        ed.download_one(entry, {}, bucket, "data")  # looked at again


def test_an_archive_metadata_outage_is_not_a_missing_file(monkeypatch):
    monkeypatch.setattr(
        "src.extraction.supplemental_search.fetch_archive_org_metadata", lambda i: None
    )
    with pytest.raises(ed.Unavailable):
        ed.file_url(ENTRY["source_metadata"]["findings"][0])


def test_a_source_that_did_not_answer_is_not_asked_again_at_once(bucket, monkeypatch):
    entry = _entry()
    monkeypatch.setattr(ed, "file_url", mock.Mock(side_effect=ed.Unavailable("down")))
    assert ed._attempt(entry, {}, bucket, "data") == "unavailable"
    monkeypatch.setattr(ed, "file_url", mock.Mock(side_effect=AssertionError("asked")))
    assert ed.download_one(entry, {}, bucket, "data") == "waiting"
    entry["source_metadata"]["download"]["attempted_at"] -= ed.RETRY_HOURS * 3600 + 1
    monkeypatch.setattr(ed, "file_url", lambda finding: ("", ""))
    assert ed.download_one(entry, {}, bucket, "data") == "none"


def test_a_copy_we_already_hold_is_not_replaced_by_the_download(bucket, monkeypatch):
    _serve(monkeypatch, _pdf(2), "pdf")
    entry = _entry()
    entry["download_path"] = "contentrepository/nara-scans/NARA-RG407-123.pdf"
    entry["availability"] = "local"
    assert ed.download_one(entry, {}, bucket, "data") == "ingested"
    assert entry["download_path"] == "contentrepository/nara-scans/NARA-RG407-123.pdf"
    assert entry["download_status"] == "downloaded"


def test_a_replaced_exact_match_starts_again(bucket, monkeypatch):
    _serve(monkeypatch, _pdf(2), "pdf")
    entry = _entry()
    assert ed.download_one(entry, {}, bucket, "data") == "ingested"
    entry["source_metadata"]["findings"][0]["url"] = "https://archive.org/details/x9"
    entry["download_status"] = "error"
    entry["download_path"] = None
    assert ed.download_one(entry, {}, bucket, "data") == "ingested"
    assert entry["source_metadata"]["download"]["finding_url"].endswith("/x9")


def test_a_failing_record_does_not_stop_the_others(tmp_path, monkeypatch):
    for n in "ab":
        (tmp_path / f"{n}.json").write_text(json.dumps(_entry()))
    calls = []

    def one(entry, config, s3, bucket):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("AccessDenied")
        return "skipped"

    monkeypatch.setattr(ed, "download_one", one)
    monkeypatch.setattr(ed, "_bucket", lambda: (object(), "data"))
    monkeypatch.setattr("src.utils.record_delta.persist_delta", lambda *a, **k: True)
    with mock.patch("src.utils.observe.observe_error") as err:
        ed.run(tmp_path, {})
    assert len(calls) == 2 and err.call_args_list[0].args[:2] == (
        "exact_download",
        "failed",
    )
    assert "s3" in err.call_args_list[0].kwargs["note"].lower()


def test_exists_is_false_only_for_not_found():
    from botocore.exceptions import ClientError

    def head(code):
        s3 = mock.Mock()
        s3.head_object.side_effect = ClientError(
            {"Error": {"Code": code}}, "HeadObject"
        )
        return s3

    assert ed.exists(head("404"), "b", "k") is False
    with pytest.raises(ClientError):
        ed.exists(head("AccessDenied"), "b", "k")


def test_an_epub_with_more_entries_than_are_read_is_not_small(tmp_path):
    p = tmp_path / "many.epub"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        for i in range(2100):
            z.writestr(f"c{i}.xhtml", "<p>x</p>")
    assert not ed.small(ed.measure(p, "epub"))


def test_archive_hosts_are_the_file_servers_not_the_wayback_machine():
    r = ed._HOSTS["archive_org"]
    assert all(
        r.fullmatch(h)
        for h in ("archive.org", "ia800.us.archive.org", "dn720.ca.archive.org")
    )
    assert not any(
        r.fullmatch(h)
        for h in ("web.archive.org", "x.web.archive.org", "archive.org.evil.com")
    )


def test_no_review_param_is_named_like_a_secret(bucket, queued_finds):
    _serve_none = None
    entry = _entry()
    ed._gate(entry, entry["source_metadata"]["findings"][0], {"pages": 40},
             {"url": "https://archive.org/download/x2/x2.pdf", "stored_key": f"source/exact/archive_org/{BIB}/{'a' * 64}.pdf",
              "intake_key": f"{ed.INTAKE_PREFIX}A_Book.pdf", "sha256": "a" * 64}, "A_Book", "pdf")  # fmt: skip
    [item] = queued_finds(ed.PROVIDER)
    assert not [
        k
        for k in item["request_params"]
        if any(w in k for w in ("key", "token", "secret", "auth", "password"))
    ]
    assert "A_Book" in item["result_summary"]


def test_a_restricted_file_is_no_file_not_an_outage(tmp_path, monkeypatch):
    monkeypatch.setattr(ed, "_hop", lambda url, source: _resp(403))
    with pytest.raises(ed.NotAvailable):
        ed.fetch("https://archive.org/download/x/x.pdf", "archive_org", tmp_path / "f")
    monkeypatch.setattr(ed, "_hop", lambda url, source: _resp(429))
    with pytest.raises(ed.Unavailable):
        ed.fetch("https://archive.org/download/x/x.pdf", "archive_org", tmp_path / "f")


def test_a_record_that_failed_unexpectedly_waits_before_the_next_try(
    bucket, monkeypatch
):
    entry = _entry()
    monkeypatch.setattr(ed, "file_url", mock.Mock(side_effect=RuntimeError("boom")))
    with mock.patch("src.utils.observe.observe_error"):
        assert ed._attempt(entry, {}, bucket, "data") == "failed"
    assert ed.download_one(entry, {}, bucket, "data") == "waiting"


def test_a_skipped_record_rechecked_while_its_source_is_down_waits_again(
    bucket, monkeypatch
):
    entry = _entry()
    entry["download_status"] = "skipped"
    entry["source_metadata"]["download"] = {
        "checked_at": 1,
        "finding_url": entry["source_metadata"]["findings"][0]["url"],
    }
    monkeypatch.setattr(ed, "file_url", mock.Mock(side_effect=ed.Unavailable("down")))
    assert ed._attempt(entry, {}, bucket, "data") == "unavailable"
    assert "download_status" not in entry
    monkeypatch.setattr(ed, "file_url", mock.Mock(side_effect=AssertionError("asked")))
    assert ed.download_one(entry, {}, bucket, "data") == "waiting"


def test_a_download_approval_never_reconciles_as_a_found_copy(monkeypatch):
    from src.enrichment import bibliography_finds as bf

    events = [
        {
            "provider": "download-approval",
            "request_params": {
                "origin_entity_type": "bibliography",
                "origin_entity_id": BIB,
            },
        },
        {
            "provider": "archive-org-find",
            "request_params": {
                "origin_entity_type": "bibliography",
                "origin_entity_id": BIB,
            },
        },
    ]
    monkeypatch.setattr("src.enrichment.fetch_review.load_events", lambda: (events, 0))
    assert [e["provider"] for e in bf.finds_index()[BIB]] == ["archive-org-find"]
