"""WD6: a URL's identity keeps every query param except tracking noise; the fetch uses the URL as
given; the reason API tells blocked from transient DNS."""

import socket
from types import SimpleNamespace

import pytest

from src.utils import url_fetch, url_hygiene, url_registry
from src.utils.result_dedup import _dedup_list as dedup_list
from src.utils.url_hygiene import clean_url, validated_fetch_url

FORUM = "https://forum.example.org/viewtopic.php"


def test_distinct_query_values_are_distinct_identities():
    assert clean_url(f"{FORUM}?t=1") != clean_url(f"{FORUM}?t=2")
    assert clean_url(f"{FORUM}?t=1") == f"{FORUM}?t=1"


@pytest.mark.parametrize(
    "param",
    [
        "utm_source=a",
        "utm_whatever=a",
        "UTM_Campaign=a",
        "fbclid=a",
        "gclid=a",
        "dclid=a",
        "msclkid=a",
        "mc_cid=a",
        "mc_eid=a",
        "sid=a",
        "sessionid=a",
        "PHPSESSID=a",
        "jsessionid=a",
        "ref=a",
        "ref_src=a",
        "_ga=a",
        "yclid=a",
        "igshid=a",
    ],
)
def test_tracking_params_are_stripped(param):
    assert clean_url(f"{FORUM}?t=1&{param}") == f"{FORUM}?t=1"


def test_param_order_is_irrelevant():
    assert clean_url(f"{FORUM}?b=2&a=1") == clean_url(f"{FORUM}?a=1&b=2")


def test_safety_rules_unchanged():
    for bad in (
        "http://localhost/x?t=1",
        "ftp://x.example.org/?t=1",
        "https://u:p@x.example.org/?t=1",
        "https://x.example.org/?t=1\n&b=2",
        "https://x.example.org/?t=" + "1" * 3000,
    ):
        assert clean_url(bad) is None
        assert validated_fetch_url(bad) is None


def test_validated_fetch_url_keeps_url_as_given_minus_fragment():
    u = f"{FORUM}?t=2&utm_source=x&sid=abc#post9"
    assert validated_fetch_url(u) == f"{FORUM}?t=2&utm_source=x&sid=abc"


def test_registry_key_uses_new_identity():
    k1 = url_registry._url_key(clean_url(f"{FORUM}?t=1"))
    k2 = url_registry._url_key(clean_url(f"{FORUM}?t=2"))
    k1b = url_registry._url_key(clean_url(f"{FORUM}?utm_source=z&t=1"))
    assert k1 != k2
    assert k1 == k1b


def test_result_dedup_keeps_two_topics_and_merges_tracking_variants():
    out = dedup_list(
        [
            {"url": f"{FORUM}?t=1", "title": "one"},
            {"url": f"{FORUM}?t=2", "title": "two"},
            {"url": f"{FORUM}?t=1&utm_source=x", "title": "one again"},
        ],
        "url",
    )
    assert len(out) == 2
    assert {e["title"] for e in out} == {"one again", "two"}  # richer title wins


class _Resp:
    def __init__(self, status, location=None):
        self.status_code = status
        self.headers = {"Location": location} if location else {}
        self.is_redirect = status in (301, 302, 303, 307, 308)
        self._wwii_text = "<html>x</html>"


def test_fetch_requests_original_url_and_follows_location_as_given(monkeypatch):
    asked = []
    pages = {
        f"{FORUM}?t=2&utm_source=x": _Resp(302, "/other.php?id=7&sid=keep&b=2&a=1#f"),
        "https://forum.example.org/other.php?id=7&sid=keep&b=2&a=1": _Resp(200),
    }

    def hop(session, url, timeout, read_body=True):
        asked.append(url)
        return pages[url]

    monkeypatch.setattr(url_fetch, "_one_hop", hop)
    resp, final, outcome, _ = url_fetch._follow_live(
        None, validated_fetch_url(f"{FORUM}?t=2&utm_source=x"), 5
    )
    assert outcome == "ok" and resp.status_code == 200
    assert asked == list(pages)
    assert final == "https://forum.example.org/other.php?id=7&sid=keep&b=2&a=1"


def test_fetch_redirect_to_unsafe_host_is_blocked(monkeypatch):
    monkeypatch.setattr(
        url_fetch,
        "_one_hop",
        lambda s, u, t, rb=True: _Resp(302, "http://169.254.169.254/x?a=1"),
    )
    _, _, outcome, _ = url_fetch._follow_live(None, f"{FORUM}?t=1", 5)
    assert outcome == "transient"


def test_fetch_passes_original_to_hop_and_identity_to_registry(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        url_fetch.url_registry, "decide", lambda c: (url_registry.GO, None)
    )
    monkeypatch.setattr(url_fetch.url_registry, "claim", lambda c: True)

    def fake_do(clean, timeout, target):
        seen.update(clean=clean, target=target)
        return SimpleNamespace()

    monkeypatch.setattr(url_fetch, "_do_fetch", fake_do)
    from src.utils import link_safety

    monkeypatch.setattr(link_safety, "is_flagged", lambda *a, **k: False)
    url_fetch.fetch(f"{FORUM}?utm_source=x&t=2&sid=9")
    assert seen["clean"] == f"{FORUM}?t=2"
    assert seen["target"] == f"{FORUM}?utm_source=x&t=2&sid=9"


def _gai(monkeypatch, result=None, exc=None):
    def fake(host, port):
        if exc:
            raise exc
        return [(0, 0, 0, "", (ip, 0)) for ip in result]

    monkeypatch.setattr(socket, "getaddrinfo", fake)


def test_fetch_refusal_reasons(monkeypatch):
    assert url_hygiene.fetch_refusal("ftp://a.example.org/") == "blocked"
    _gai(monkeypatch, ["93.184.216.34"])
    assert url_hygiene.fetch_refusal("https://a.example.org/") == "ok"
    _gai(monkeypatch, ["10.0.0.1"])
    assert url_hygiene.fetch_refusal("https://a.example.org/") == "blocked"
    _gai(monkeypatch, exc=socket.gaierror(socket.EAI_AGAIN, "again"))
    assert url_hygiene.fetch_refusal("https://a.example.org/") == "transient"
    assert url_hygiene.resolved_host_is_safe("a.example.org") is None
    _gai(monkeypatch, exc=socket.gaierror(socket.EAI_NONAME, "nx"))
    assert url_hygiene.fetch_refusal("https://a.example.org/") == "blocked"
    _gai(monkeypatch, exc=OSError("net down"))
    assert url_hygiene.fetch_refusal("https://a.example.org/") == "transient"


SECRET_PARAMS = [
    "token=s3",
    "access_token=s3",
    "auth=s3",
    "api_key=s3",
    "apikey=s3",
    "KEY=s3",
    "sig=s3",
    "signature=s3",
    "X-Amz-Algorithm=s3",
    "X-Amz-Credential=s3",
    "X-Amz-Signature=s3",
    "X-Amz-Security-Token=s3",
    "X-Amz-Date=s3",
    "X-Amz-Expires=s3",
    "X-Amz-SignedHeaders=s3",
    "Expires=s3",
    "Policy=s3",
    "Key-Pair-Id=s3",
    "password=s3",
    "pwd=s3",
    "session=s3",
]


@pytest.mark.parametrize("param", SECRET_PARAMS)
def test_secret_params_are_not_in_identity_nor_logs(param):
    url = f"{FORUM}?t=1&{param}"
    assert clean_url(url) == f"{FORUM}?t=1"
    assert url_hygiene.has_secret_params(url)
    assert "s3" not in url_hygiene.redact_url(url)
    assert "t=1" in url_hygiene.redact_url(url)
    assert validated_fetch_url(url) == url  # the live fetch still carries it


def test_no_secret_means_no_change():
    assert not url_hygiene.has_secret_params(f"{FORUM}?t=1&page=2")
    assert url_hygiene.redact_url(f"{FORUM}?t=1") == f"{FORUM}?t=1"


@pytest.mark.parametrize("param", ["cb=123", "_=123"])
def test_cache_busters_dropped_but_ts_and_t_kept(param):
    assert clean_url(f"{FORUM}?t=1&{param}") == f"{FORUM}?t=1"
    assert clean_url(f"{FORUM}?ts=5&t=1") == f"{FORUM}?t=1&ts=5"


def _walled(monkeypatch, archive_calls):
    from src.enrichment import wayback

    monkeypatch.setattr(
        url_fetch, "_follow_live", lambda *a, **k: (None, None, "transient", None)
    )
    monkeypatch.setattr(
        wayback,
        "fetch_archived",
        lambda u, timeout=20: archive_calls.append(u) or None,
    )


def test_secret_url_never_goes_to_wayback(monkeypatch):
    calls = []
    _walled(monkeypatch, calls)
    res = url_fetch._do_fetch(f"{FORUM}?t=1", 5, f"{FORUM}?t=1&token=s3")
    assert calls == []
    assert res.source == url_fetch.BLOCKED_NO_ARCHIVE


def test_plain_url_still_falls_back_to_wayback(monkeypatch):
    calls = []
    _walled(monkeypatch, calls)
    url_fetch._do_fetch(f"{FORUM}?t=1", 5, f"{FORUM}?t=1&sid=9")
    assert calls == [f"{FORUM}?t=1&sid=9"]


def test_redirect_log_redacts_secret(monkeypatch, caplog):
    monkeypatch.setattr(
        url_fetch,
        "_one_hop",
        lambda s, u, t, rb=True: _Resp(302, "http://169.254.169.254/x?token=s3"),
    )
    with caplog.at_level("WARNING"):
        url_fetch._follow_live(None, f"{FORUM}?t=1&api_key=s3", 5)
    assert "s3" not in caplog.text and "REDACTED" in caplog.text


def test_safe_get_uses_shared_check_and_fetches_original(monkeypatch):
    got = {}
    _gai(monkeypatch, ["93.184.216.34"])
    resp = SimpleNamespace(close=lambda: None)

    def fake_pinned(target, host, vetted, **kw):
        got.update(target=target, host=host, vetted=vetted)
        return resp

    monkeypatch.setattr(url_hygiene, "_pinned_get", fake_pinned)
    monkeypatch.setattr(url_hygiene, "_capped_body_and_reason", lambda *a: (b"x", "ok"))
    url = f"{FORUM}?t=1&token=s3&sid=9#f"
    assert url_hygiene.fetch_refusal(url) == "ok"
    assert url_hygiene.safe_get(url) is resp
    assert got["target"] == f"{FORUM}?t=1&token=s3&sid=9"
    assert got["host"] == "forum.example.org"


@pytest.mark.parametrize(
    "ips,exc",
    [(["10.0.0.1"], None), (None, socket.gaierror(socket.EAI_AGAIN, "x"))],
)
def test_safe_get_refuses_exactly_when_fetch_refusal_does(monkeypatch, ips, exc):
    _gai(monkeypatch, ips, exc)
    called = []
    monkeypatch.setattr(url_hygiene, "_pinned_get", lambda *a, **k: called.append(1))
    assert url_hygiene.fetch_refusal("https://a.example.org/?token=s3") != "ok"
    assert url_hygiene.safe_get("https://a.example.org/?token=s3") is None
    assert called == []


def test_safe_browsing_never_sees_credential_params(monkeypatch):
    from src.utils import link_safety, url_hygiene

    seen = []

    def flagged(url, seen_in=""):
        seen.append(url)
        raise link_safety.LinkFlagged("stop here")

    monkeypatch.setattr(link_safety, "is_flagged", flagged)
    try:
        url_hygiene._pinned_get_once(
            "https://example.org/a?token=SECRET&id=1",
            "example.org",
            ["93.184.216.34"],
            timeout=5,
            headers={},
        )
    except Exception:  # noqa: BLE001 - stopped at the Safe Browsing check on purpose
        pass
    assert seen and "SECRET" not in seen[0] and "id=1" in seen[0]
