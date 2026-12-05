"""D29: the open-source blocklists checked locally before Google (tier 1 of the link check)."""

import hashlib
import json

import pytest

from src.utils import link_safety as ls
from src.utils import open_blocklists as ob
from src.utils.storage import LocalStorage

EVIL = "phish-login.example-bad.xyz"
NOW = "2099-01-01T00:00:00+00:00"
_REAL_READ_INDEX = ob._read_index  # imported before the conftest fixture replaces it


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = LocalStorage(tmp_path / "link-lists")
    monkeypatch.setattr(ob, "_store", lambda: s)
    return s


def _built(store, lists, psl=None):
    """An index of ``lists`` (name -> domains) in ``store``, as a refresh writes it."""
    data = ob.index_text(ob.build_index(lists, psl)).encode("ascii")
    name = f"index-{hashlib.sha256(data).hexdigest()[:16]}.txt"
    store.write_bytes(name, data)
    sources = {
        n: {"file": f"{n}/x.txt", "sha256": "s", "fetched_at": NOW} for n in lists
    }
    store.write_json(
        "manifest.json",
        {
            "built_at": NOW,
            "index_sha256": hashlib.sha256(data).hexdigest(),
            "index_file": name,
            "order": list(ob.SOURCES),
            "sources": sources,
        },
    )


@pytest.fixture
def lists(store, monkeypatch):
    """The link check sees these lists (the conftest hides any locally built index)."""
    monkeypatch.setattr(ob, "_read_index", _REAL_READ_INDEX)
    ob.reset()
    _built(
        store,
        {
            "phishing_database": [EVIL],
            "hagezi_tif": [EVIL, "malware-cdn.example-bad.net"],
        },
    )
    return store


# --- parsing, the index, matching --------------------------------------------------------------


def test_a_list_file_gives_its_plain_ascii_domains():
    text = (
        "# comment\n\nEXAMPLE-bad.xyz\n*.wild.example-bad.net\n.dot.bad.org\nnot a domain\nx\n"
        "1.2.3.4\nbücher.example\nxn--bcher-kva.example\n"
    )
    assert ob.parse(text) == [
        "example-bad.xyz",
        "wild.example-bad.net",
        "dot.bad.org",
        "xn--bcher-kva.example",
    ]


def test_the_index_round_trips_and_says_which_lists_list_a_domain():
    index = ob.build_index(
        {"phishindex": ["a.bad.xyz"], "hagezi_tif": ["a.bad.xyz", "b.bad.xyz"]}
    )
    back = ob.index_from_bytes(ob.index_text(index).encode("ascii"))
    assert back == index and len(index[0]) == 2
    assert ob._entry(back, "a.bad.xyz") == 0b110 and ob._entry(back, "c.bad.xyz") == 0


def test_an_unsorted_or_malformed_index_is_refused():
    good = ob.index_text(ob.build_index({"phishindex": ["a.bad.xyz", "b.bad.xyz"]}))
    with pytest.raises(ValueError, match="out of order"):
        ob.index_from_bytes("".join(reversed(good.splitlines(keepends=True))).encode())
    with pytest.raises(ValueError):
        ob.index_from_bytes(good.replace(" ", "x", 1).encode())
    with pytest.raises(ValueError):
        ob.index_from_bytes(b"short\n")


def test_a_listed_domain_covers_its_subdomains_not_its_parents(lists):
    assert ob.match(EVIL)["domain"] == EVIL
    found = ob.match("cdn." + EVIL)["lists"]
    assert [x["name"] for x in found] == ["phishing_database", "hagezi_tif"]
    assert (
        found[0]["file"] == "phishing_database/x.txt"
    )  # the copy that lists it: provenance
    assert ob.match("example-bad.xyz") is None and ob.match("unrelated.org") is None


def test_an_excluded_host_is_never_flagged_by_a_list(store, lists):
    _built(store, {"phishindex": ["archive.org", "sites.example-host.com"]})
    ob.reset()
    assert ob.match("archive.org") is None and ob.match("www.archive.org") is None
    assert ob.match("sites.example-host.com") is not None
    assert (
        ob.match("sites.example-host.com", {"list_exclusions": ["example-host.com"]})
        is None
    )


def test_a_shared_platform_root_never_matches_but_a_listed_site_on_it_does(
    store, lists
):
    _built(store, {"phishindex": ["bit.ly", "netlify.app", "evil.netlify.app"]})
    ob.reset()
    assert ob.match("bit.ly") is None and ob.match("netlify.app") is None
    assert ob.match("good.netlify.app") is None
    assert ob.match("www.evil.netlify.app")["domain"] == "evil.netlify.app"


_PSL_TEXT = (
    "// psl\n"
    + "".join(f"s{i}.example\n" for i in range(1200))
    + "netlify.app\n*.compute-1.amazonaws.com\n!www.s1.example\n"
)


def test_a_public_suffix_entry_matches_only_that_host(store, lists):
    psl = ob.suffix_rules(_PSL_TEXT)
    ec2 = "ec2-1-2-3-4.compute-1.amazonaws.com"
    _built(store, {"phishindex": ["s1.example", ec2, "evil.s2.example"]}, psl)
    ob.reset()
    assert ob.match("s1.example")["match"] == "host"  # the suffix host itself
    assert ob.match("site.s1.example") is None  # a site under a suffix is not covered
    assert ob.match(ec2)["match"] == "host"
    assert ob.match("www.evil.s2.example")["domain"] == "evil.s2.example"
    assert not ob.is_public_suffix("www.s1.example", psl)  # an exception rule


@pytest.mark.parametrize("host", ["1.2.3.4", "[::1]", "", "localhost"])
def test_an_ip_or_bare_host_is_not_matched(lists, host):
    assert ob.match(host) is None


def test_no_index_checks_nothing_and_is_said_once(caplog):
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    ob.reset()
    with caplog.at_level("WARNING"):
        for _ in range(3):
            assert ob.match(EVIL) is None
    assert caplog.text.count("open_blocklists.unavailable") <= 1


def test_an_index_that_is_not_the_manifests_is_refused(store, lists, caplog):
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    store.write_bytes(
        store.read_json("manifest.json")["index_file"],
        ob.index_text(ob.build_index({"phishindex": ["x.bad.xyz"]})).encode(),
    )
    ob.reset()
    with caplog.at_level("WARNING"):
        assert ob.match(EVIL) is None
    assert "not_the_index_the_manifest_describes" in caplog.text


def test_a_failed_read_is_tried_again_in_minutes_not_on_every_url(lists, monkeypatch):
    calls = []
    monkeypatch.setattr(ob, "_read_index", lambda: calls.append(1) or None)
    ob.reset()
    ob.match(EVIL)
    ob.match(EVIL)
    assert len(calls) == 1
    ob._state["next"] = 0.0  # 5 minutes later
    ob.match(EVIL)
    assert len(calls) == 2


def test_a_stale_list_is_said_and_still_used(store, lists, caplog):
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    manifest = store.read_json("manifest.json")
    manifest["sources"]["hagezi_tif"]["fetched_at"] = "2020-01-01T00:00:00+00:00"
    store.write_json("manifest.json", manifest)
    ob.reset()
    with caplog.at_level("WARNING"):
        assert ob.match(EVIL) is not None
    assert (
        "blocklist hagezi_tif" in caplog.text and "download is failing" in caplog.text
    )


# --- the link check: tier 1 first, Google only for the rest ---------------------------------


@pytest.fixture
def checked(lists, monkeypatch):
    """The link check with a key, an in-memory record store, and a recording Google."""
    records, asked, alerts = {}, [], []
    monkeypatch.setattr(
        ls, "_config", lambda: {}
    )  # on (the local config.yaml may turn it off)
    monkeypatch.setenv(ls.KEY_ENV, "k")
    monkeypatch.setattr(ls, "_cache_get", lambda src, url: records.get((src, url)))
    monkeypatch.setattr(
        ls,
        "_cache_put",
        lambda src, url, value, days: records.__setitem__((src, url), value),
    )
    monkeypatch.setattr(ls, "_lookup", lambda urls, key: asked.extend(urls) or {})
    monkeypatch.setattr(ls, "_alert", lambda record: alerts.append(record))
    return records, asked, alerts


def test_a_listed_url_is_flagged_without_asking_google(checked):
    _records, asked, alerts = checked
    out = ls.flagged(
        [f"https://{EVIL}/login", "https://good.example.org/x"], seen_in="test"
    )
    assert list(out) == [f"https://{EVIL}/login"]
    record = out[f"https://{EVIL}/login"]
    assert record["provider"] == "openlist:phishing_database+hagezi_tif"
    assert record["match"]["domain"] == EVIL and record["advisory"] is None
    assert record["match"]["lists"][0]["file"] == "phishing_database/x.txt"
    assert asked == ["https://good.example.org/x"]  # only what the lists did not flag
    assert len(alerts) == 1


def test_a_listed_domain_is_alerted_once_a_day_not_once_per_url(checked):
    _records, _asked, alerts = checked
    for page in ("a", "b", "c", "a"):
        assert ls.is_flagged(f"https://{EVIL}/{page}")
    assert len(alerts) == 1


def test_a_list_flag_ends_when_the_list_drops_the_domain(checked, store):
    _records, asked, _alerts = checked
    assert ls.is_flagged(f"https://{EVIL}/x")
    _built(store, {"phishindex": ["other.example-bad.net"]})
    ob.reset()
    assert not ls.is_flagged(f"https://{EVIL}/x")  # the old record does not hold it
    assert asked == [ls.normalize(f"https://{EVIL}/x")]  # Google decides now


def test_a_list_flag_is_kept_a_month_a_google_flag_ten_years(monkeypatch):
    kept = []
    monkeypatch.setattr(ls, "_cache_get", lambda src, url: None)
    monkeypatch.setattr(
        ls, "_cache_put", lambda src, url, v, days: kept.append((src, days))
    )
    monkeypatch.setattr(ls, "_alert", lambda r: None)
    ls._flag(
        "https://a.example/",
        ["LISTED"],
        "",
        provider="openlist:phishindex",
        match={"domain": "a.example"},
    )
    ls._flag("https://b.example/", ["MALWARE"], "")
    assert (ls._FLAGGED_SOURCE, ls._LIST_RECORD_DAYS) in kept
    assert (ls._FLAGGED_SOURCE, ls._RECORD_DAYS) in kept


def test_a_list_hit_beats_googles_clean_answer(checked):
    records, asked, _alerts = checked
    records[(ls._CLEAN_SOURCE, ls.normalize(f"https://{EVIL}/x"))] = ls._CLEAN
    assert ls.is_flagged(f"https://{EVIL}/x") and asked == []


def test_an_operator_allow_wins_over_a_list(checked):
    records, asked, alerts = checked
    records[(ls._ALLOWED_SOURCE, ls.normalize(f"https://{EVIL}/x"))] = "{}"
    assert not ls.is_flagged(f"https://{EVIL}/x") and alerts == [] and asked == []


def test_without_a_google_key_the_lists_still_check_and_nothing_else_is_read(
    lists, monkeypatch
):
    reads = []
    monkeypatch.setattr(ls, "_config", lambda: {})
    monkeypatch.delenv(ls.KEY_ENV, raising=False)
    monkeypatch.setattr(ls, "_cache_get", lambda src, url: reads.append(src))
    monkeypatch.setattr(ls, "_cache_put", lambda *a, **k: None)
    monkeypatch.setattr(ls, "_alert", lambda record: None)
    monkeypatch.setattr(
        ls, "_lookup", lambda *a: pytest.fail("Google asked without a key")
    )
    assert ls.is_flagged(f"https://{EVIL}/x")
    reads.clear()
    assert not ls.is_flagged("https://good.example.org/x")
    assert reads == []  # no cache read for a URL nobody would be asked about


def test_without_a_key_the_warning_says_the_lists_still_check(monkeypatch, caplog):
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    monkeypatch.setattr(ls, "_config", lambda: {})
    monkeypatch.delenv(ls.KEY_ENV, raising=False)
    with caplog.at_level("WARNING"):
        ls._api_key()
    assert "only the open-source blocklists check them" in caplog.text


def test_the_alert_names_the_lists_and_how_to_clear_a_domain(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "src.utils.observe.publish_alert", lambda subject, line: sent.append(line)
    )
    ls._alert({
        "url": f"https://{EVIL}/x", "threats": ["LISTED"], "seen_in": [],
        "provider": "openlist:phishindex\nOBSERV forged", "match": {"domain": EVIL},
    })  # fmt: skip
    assert (
        "open-source blocklists phishindex" in sent[0] and "list_exclusions" in sent[0]
    )
    assert "Advisory provided by Google" not in sent[0] and "hxxps://" in sent[0]
    assert "\n" not in sent[0]


# --- the daily refresh ------------------------------------------------------------------------


class _Resp:
    def __init__(self, text, status=200):
        self.status_code, self._body = status, text.encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, n):
        for i in range(0, len(self._body), 4096):  # many chunks: read to the end
            yield self._body[i : i + 4096]


def _many(prefix, n=1200):
    return "".join(f"{prefix}{i}.example-bad.xyz\n" for i in range(n))


def _bodies(**over):
    out = {spec["url"]: _many(name) for name, spec in ob.SOURCES.items()}
    out[ob.PSL["url"]] = _PSL_TEXT
    out.update(over)
    return out


def _serve(monkeypatch, bodies):
    monkeypatch.setattr(
        "requests.get",
        lambda url, **k: (
            bodies[url] if isinstance(bodies[url], _Resp) else _Resp(bodies[url])
        ),
    )


def test_a_refresh_keeps_each_list_with_its_provenance_and_builds_the_index(
    store, monkeypatch
):
    bodies = _bodies()
    _serve(monkeypatch, bodies)
    assert ob.refresh() == 3
    manifest = store.read_json("manifest.json")
    assert manifest["domains"] == 3600 and manifest["psl"]["licence"] == "MPL-2.0"
    assert (
        manifest["index_sha256"]
        == hashlib.sha256(store.read_bytes(manifest["index_file"])).hexdigest()
    )
    for name, spec in ob.SOURCES.items():
        meta = manifest["sources"][name]
        assert meta["licence"] == spec["licence"] and meta["entries"] == 1200
        assert (
            meta["sha256"] == hashlib.sha256(bodies[spec["url"]].encode()).hexdigest()
        )
        assert store.read_bytes(meta["file"]).decode() == bodies[spec["url"]]
    assert ob.refresh() == 0  # once a day


def test_nothing_new_does_not_make_old_lists_look_fresh(store, monkeypatch, caplog):
    from src.utils.observe import reset_counted_warnings

    _serve(monkeypatch, _bodies())
    ob.refresh()
    manifest = store.read_json("manifest.json")
    for m in manifest["sources"].values():
        m["fetched_at"] = "2020-01-01T00:00:00+00:00"
    manifest["attempted_at"] = "2020-01-01T00:00:00+00:00"
    store.write_json("manifest.json", manifest)
    built = manifest["built_at"]
    monkeypatch.setattr("requests.get", lambda url, **k: _Resp("", 503))
    reset_counted_warnings()
    with caplog.at_level("WARNING"):
        assert ob.refresh() == 0
    after = store.read_json("manifest.json")
    assert after["built_at"] == built  # not rebuilt: nothing changed
    assert after["attempted_at"] > "2020-01-02"  # tried today: not again on every pass
    assert caplog.text.count("open_blocklists.stale") == 3


def test_a_failed_truncated_or_jumping_download_keeps_the_last_copy(
    store, monkeypatch, caplog
):
    _serve(monkeypatch, _bodies())
    ob.refresh()
    first = store.read_json("manifest.json")["sources"]
    bad = _bodies(**{
        ob.SOURCES["phishindex"]["url"]: _Resp("", 500),
        ob.SOURCES["hagezi_tif"]["url"]: "only.example-bad.xyz\n",
        ob.SOURCES["phishing_database"]["url"]: _many("big", 5000),  # x4: held
    })  # fmt: skip
    _serve(monkeypatch, bad)
    with caplog.at_level("WARNING"):
        assert ob.refresh(force=True) == 0
    assert store.read_json("manifest.json")["sources"] == first
    assert caplog.text.count("open_blocklists.download_failed") == 3
    assert "changed_by" in caplog.text


def test_a_kept_copy_that_changed_is_refused_at_the_rebuild(store, monkeypatch, caplog):
    _serve(monkeypatch, _bodies())
    ob.refresh()
    good = store.read_json("manifest.json")["index_file"]
    meta = store.read_json("manifest.json")["sources"]["phishindex"]
    store.write_bytes(meta["file"], b"tampered.example\n")
    _serve(monkeypatch, _bodies(**{
        ob.SOURCES["phishindex"]["url"]: _Resp("", 500),  # its kept (tampered) copy is used
        ob.SOURCES["hagezi_tif"]["url"]: _many("changed"),  # a change: the index is rebuilt
    }))  # fmt: skip
    with caplog.at_level("ERROR"):
        ob.refresh(force=True)
    assert "refresh_failed" in caplog.text
    assert (
        store.read_json("manifest.json")["index_file"] == good
    )  # the last index stays


def test_a_list_too_large_is_refused_and_no_empty_index_is_written(store, monkeypatch):
    monkeypatch.setattr(ob, "_MAX_BYTES", 100)
    _serve(monkeypatch, _bodies())
    assert ob.refresh() == 0
    assert store.read_json("manifest.json").get("index_sha256") is None


def test_a_refresh_never_stops_phase3(monkeypatch, caplog):
    monkeypatch.setattr(ob, "_store", lambda: (_ for _ in ()).throw(RuntimeError("s3")))
    with caplog.at_level("ERROR"):
        assert ob.refresh() == 0
    assert "open_blocklists.refresh_failed" in caplog.text


def test_old_list_copies_go_the_used_ones_stay(store):
    store.write_bytes("phishindex/2000-01-01.txt", b"x")
    store.write_bytes("phishindex/2000-01-02.txt", b"x")
    ob._prune(store, [{"file": "phishindex/2000-01-02.txt"}])
    assert store.list_files("phishindex", "*.txt") == ["phishindex/2000-01-02.txt"]


def test_everything_written_is_text():
    """S3 sends non-text to the ClamAV staging area: the lists and the index must be text."""
    from src.ingestion.av_scan import needs_scan

    body = ob.index_text(ob.build_index({"phishindex": ["a.bad.xyz"]})).encode("ascii")
    assert not needs_scan("link-lists/index.txt", body)
    assert not needs_scan("link-lists/phishindex/2026-11-28.txt", _many("a").encode())
    assert not needs_scan("link-lists/manifest.json", json.dumps({}).encode())


def test_only_licences_confirmed_for_our_use():
    assert {s["licence"] for s in ob.SOURCES.values()} <= {"MIT", "GPL-3.0"}
    assert ob.PSL["licence"] == "MPL-2.0"


# --- review round 2 -----------------------------------------------------------------------


def test_threads_wait_for_the_first_load_instead_of_going_unchecked(lists, monkeypatch):
    import threading
    import time as _time

    real = ob._read_index
    started = threading.Event()

    def slow():
        started.set()
        _time.sleep(0.3)
        return real()

    monkeypatch.setattr(ob, "_read_index", slow)
    ob.reset()
    first = threading.Thread(target=ob.match, args=(EVIL,))
    first.start()
    started.wait(2)
    assert ob.match(EVIL) is not None  # waited for the load, did not skip the lists
    first.join()


def test_a_reader_never_pairs_a_manifest_with_another_index(store, monkeypatch):
    _serve(monkeypatch, _bodies())
    ob.refresh()
    old = store.read_json("manifest.json")
    _serve(monkeypatch, _bodies(**{ob.SOURCES["phishindex"]["url"]: _many("new")}))
    ob.refresh(force=True)
    new = store.read_json("manifest.json")
    assert new["index_file"] != old["index_file"]
    assert store.exists(
        old["index_file"]
    )  # the previous one stays for a reader holding it
    assert set(store.list_files("", "index-*.txt")) == {
        old["index_file"],
        new["index_file"],
    }


def test_the_index_is_rebuilt_only_when_a_list_changed(store, monkeypatch):
    _serve(monkeypatch, _bodies())
    ob.refresh()
    built = store.read_json("manifest.json")["built_at"]
    ob.refresh(force=True)  # the same bytes again
    assert store.read_json("manifest.json")["built_at"] == built


def test_the_bits_are_read_in_the_order_the_index_was_built_with(store, lists):
    manifest = store.read_json("manifest.json")
    manifest["order"] = list(reversed(ob.SOURCES))
    store.write_json("manifest.json", manifest)
    ob.reset()
    names = [x["name"] for x in ob.match("malware-cdn.example-bad.net")["lists"]]
    assert names == [list(reversed(ob.SOURCES))[2]]  # bit 2 in the built order


def test_an_unchanged_list_is_not_said_stale_and_not_copied_again(
    store, monkeypatch, caplog
):
    from src.utils.observe import reset_counted_warnings

    _serve(monkeypatch, _bodies())
    ob.refresh()
    manifest = store.read_json("manifest.json")
    for m in manifest["sources"].values():
        m["fetched_at"] = "2020-01-01T00:00:00+00:00"  # last changed long ago
    store.write_json("manifest.json", manifest)
    copies = len(store.list_files("phishindex", "*.txt"))
    reset_counted_warnings()
    with caplog.at_level("WARNING"):
        ob.refresh(force=True)  # the same bytes: downloaded fine
    after = store.read_json("manifest.json")
    assert all(m["fetched_at"] > "2020-01-02" for m in after["sources"].values())
    assert "open_blocklists.stale" not in caplog.text
    assert len(store.list_files("phishindex", "*.txt")) == copies


@pytest.mark.parametrize(
    "change", [{"order": 7}, {"order": ["a"] * 8}, {"sources": []}, {"order": [1]}]
)
def test_a_manifest_not_in_its_shape_is_no_index(store, lists, change, caplog):
    manifest = store.read_json("manifest.json")
    store.write_json("manifest.json", {**manifest, **change})
    ob.reset()
    assert ob.match(EVIL) is None
