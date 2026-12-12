"""F2: observe sanitising of invisible text, secret masking, re-entrant locks, bounded counts."""

import logging
import threading

import pytest

from src.utils import observe as ob
from src.utils import text_controls as tc
from src.utils import url_hygiene as uh

INVISIBLES = [
    "\u200e", "\u200f", "\u061c", "\u200b", "\u2060", "\ufeff", "\u00ad", "\u180e",
    "\ufff9", "\ufffa", "\ufffb", "\U000e0041", "\U000e007f", "\u202e", "\u2066",
]  # fmt: skip


@pytest.mark.parametrize("ch", INVISIBLES)
def test_invisible_deleted_on_value_and_note_paths(ch):
    assert ob._safe(f"a{ch}b") == "ab"
    assert ob._safe_note(f"go{ch}od note") == "good note"


def test_controls_become_space_and_still_collapse():
    assert ob._safe("a\x1b[31m\u2028b") == "a_[31m_b"
    assert ob._safe_note("a\x00b\u2029c\x85d") == "a b c d"


def test_url_hygiene_public_names_still_work():
    assert uh.LINE_CONTROLS is tc.LINE_CONTROLS and uh.INVISIBLE is tc.INVISIBLE
    assert uh.scrub("a\u200bb\nc") == "ab c"
    assert (
        uh.redact_url("https://h/p?token=abc&x=1") == "https://h/p?token=REDACTED&x=1"
    )


@pytest.mark.parametrize(
    "raw, secret",
    [
        (
            "https://b.s3.amazonaws.com/k?X-Amz-Signature=deadbeef&X-Amz-Credential=AKIAABCDEFGHIJKLMNOP%2F2024&a=1",  # gitleaks:allow - a test fixture, not a secret
            "deadbeef",
        ),
        ("GET https://h/p?x=1&access_token=SECRETVAL failed", "SECRETVAL"),
        ("X-Amz-Security-Token=TOK123 bad", "TOK123"),
        ("error api_key=KKK123 and password=hunter2", "hunter2"),
        ("api-key=KKK123", "KKK123"),
        ("Authorization: Bearer abc.def-123", "abc.def-123"),
        ("denied for AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
        ("role ASIAIOSFODNN7EXAMPLE", "ASIAIOSFODNN7EXAMPLE"),
        ("client_secret=zzz999", "zzz999"),
    ],
)
def test_mask_secrets(raw, secret):
    out = tc.mask_secrets(raw)
    assert secret not in out and "***" in out


def test_mask_secrets_keeps_innocent_text():
    assert tc.mask_secrets("https://h/p?page=2&q=tank") == "https://h/p?page=2&q=tank"
    assert tc.mask_secrets("book=Foo key=value") == "book=Foo key=value"


def test_logged_line_and_slack_publish_are_masked(monkeypatch, caplog):
    sent = []
    monkeypatch.setattr(ob, "_slack_enabled", lambda: True)
    monkeypatch.setattr(
        ob, "publish_alert", lambda subj, body: sent.append(body) or True
    )
    ob.reset_alert_state()
    with caplog.at_level(logging.DEBUG):
        ob.observe_error(
            "f2",
            "leak",
            note="HTTP 403 for https://b/k?X-Amz-Signature=SIGSIG&a=1",
            err="Bearer TOKTOK",
        )
    assert sent and "SIGSIG" not in sent[0] and "TOKTOK" not in sent[0]
    assert "SIGSIG" not in caplog.text and "TOKTOK" not in caplog.text
    assert "OBSERV f2.leak status=error" in sent[0]
    ob.reset_alert_state()


def test_escalate_masks_even_when_called_directly(monkeypatch):
    sent = []
    monkeypatch.setattr(ob, "_slack_enabled", lambda: True)
    monkeypatch.setattr(
        ob, "publish_alert", lambda subj, body: sent.append(body) or True
    )
    ob.reset_alert_state()
    ob._escalate_to_slack("s", "e", "OBSERV s.e status=error — token=ABC")
    assert "ABC" not in sent[0]
    ob.reset_alert_state()


def test_locks_are_reentrant(monkeypatch):
    monkeypatch.setattr(ob, "_slack_enabled", lambda: True)
    monkeypatch.setattr(ob, "publish_alert", lambda s, b: True)
    ob.reset_alert_state()
    done = []

    def run():
        with ob._slack_lock, ob._counts_lock:  # the interrupted code holds both
            ob.observe_error(
                "f2", "sigterm"
            )  # the "signal handler" runs on the same thread
            ob.observe_warn_counted("f2", "w", key=("k",), note="n")
            ob.reset_alert_state()
        done.append(True)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(5)
    assert done == [True]
    ob.reset_counted_warnings()


def test_counted_key_parts_and_size_bounded(monkeypatch):
    ob.reset_counted_warnings()
    ob.observe_warn_counted("f2", "long", key=("x" * 500,), note="n")
    (k,) = ob.counted_warning_totals("f2", "long")
    assert len(k[0]) == 60
    ob.reset_counted_warnings()
    monkeypatch.setattr(ob, "_COUNTS_MAX", 3)
    lines = []
    monkeypatch.setattr(
        ob, "observe_warn", lambda *a, **k: lines.append(k.get("count"))
    )
    for i in range(6):
        ob.observe_warn_counted("f2", "many", key=(i,), note="n")
    assert len(ob._counts) <= 4
    assert ob.counted_warning_totals("f2", "many")[("__overflow__",)] == 3
    assert lines.count(1) == 4  # 3 real keys + the overflow bucket's first occurrence
    ob.reset_counted_warnings()


# ---- G2: linear-time, wider and more precise mask_secrets ----------------------------------
import time  # noqa: E402


def _elapsed(text: str) -> float:
    best = float("inf")
    for _ in range(3):  # best of three: a busy CI runner adds noise, never removes it
        t = time.perf_counter()
        tc.mask_secrets(text)
        best = min(best, time.perf_counter() - t)
    return best


@pytest.mark.parametrize(
    "adv",
    [
        "a-" * 50000 + "token",
        "token" * 20000,
        "api_key" * 14000,
        "-".join(["secretly"] * 500) * 25,
        "eyJ" * 33000,
        "xox" * 33000,
        "a" + " " * 100000 + "b",
        "?" + "a=?" * 30000,
        "http://" + "a:" * 40000,
        "Bearer " * 14000,
        "Basic_" * 16000,
    ],
)
def test_mask_secrets_is_linear_on_adversarial_input(adv):
    """No ReDoS: quadrupling the input at most ~quadruples the time (quadratic would be 16x; the
    8x bound leaves 2x either side, so parallel test workers sharing the CPU do not trip it), and
    a 100k-character input stays far below a second-scale stall even on a slow runner.
    """
    quarter = adv[: len(adv) // 4]
    t_quarter, t_full = _elapsed(quarter), _elapsed(adv)
    assert t_full < 5.0
    assert t_full < 8.0 * max(t_quarter, 0.005)


@pytest.mark.parametrize(
    "raw, secret",
    [
        ("Authorization:_Bearer_sk-live-123", "sk-live-123"),
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        (
            "Authorization: Token abcDEF123456",  # gitleaks:allow - a test fixture
            "abcDEF123456",  # gitleaks:allow
        ),
        ("password: hunter2", "hunter2"),
        ("api_key: KKK123", "KKK123"),
        ('{"token": "abc123"}', "abc123"),
        ("{'access_token': 'abc123'}", "abc123"),
        ('{"password":"x y z"}', "x y z"),
        ("X-API-Key: KKK123", "KKK123"),
        ("client_secret: ZZZ", "ZZZ"),
        ("SessionToken: FQoGZXIvYXdz", "FQoGZXIvYXdz"),
        ("SecretAccessKey wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
        (
            "aws_secret_access_key=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            "wJalrXUtnFEMI",
        ),
        ("https://user:pw0rd@host/p", "pw0rd"),
        ("key xai-" + "A1b2C3d4" * 6, "A1b2C3d4"),
        ("ghp_" + "a1B2" * 10, "a1B2a1B2"),
        ("github_pat_" + "a1B2" * 10, "a1B2a1B2"),
        ("xoxb-1234567890-abcdefghij", "abcdefghij"),
        ("eyJhbGciOi.eyJzdWIiOiIx.SflKxwRJSMeKKF2QT4f", "SflKxwRJSMeKKF2QT4f"),
        ("X-Goog-Signature=abc123", "abc123"),
        ("?X-Goog-Credential=cred123&a=1", "cred123"),
        ("Cookie: sid=abc; other=def", "other=def"),
        ("Set-Cookie: sid=abc123; Path=/", "abc123"),
        ("tok IQoJ" + "b3JpZ2luX2Vj" * 8, "b3JpZ2luX2Vj"),
        ("FwoG" + "ZXIvYXdzE" * 8, "ZXIvYXdzE"),
        ("?a=1;sig=abc123", "abc123"),
        ("X-Amz-Signature=abc_headers_x", "headers_x"),
        ("Authorization=abc123def", "abc123def"),
        ("error_api_key=KKK", "KKK"),
        ("sessiontoken=KKK", "KKK"),
    ],
)
def test_mask_secrets_more_forms(raw, secret):
    out = tc.mask_secrets(raw)
    assert secret not in out and "***" in out


@pytest.mark.parametrize(
    "raw",
    [
        "tokens=50",
        "max_tokens=200",
        "token_count=7",
        "secretary=Stimson",
        "authorization=granted",
        "Basic training began",
        "Token count was high",
        "sha=" + "a" * 40,
        "etag 0123456789abcdef0123456789abcdef01234567",
        "s3://bucket/" + "A" * 40,
        "book=Foo key=value",
        "https://h/p?page=2&q=tank",
        "http://host:8080/path",
        "time: 12:30 note: ok",
    ],
)
def test_mask_secrets_leaves_innocent_text(raw):
    assert tc.mask_secrets(raw) == raw


def test_mask_secrets_long_text_is_chunked_and_still_masks():
    text = ("filler " * 20000) + " password=hunter2 " + ("filler " * 20000)
    assert "hunter2" not in tc.mask_secrets(text)


def test_publish_alert_masks_subject_and_message(monkeypatch):
    sent = {}

    class _Sns:
        def publish(self, **kw):
            sent.update(kw)

    monkeypatch.setattr(ob, "_sns_client", lambda *a, **k: _Sns())
    monkeypatch.setattr("src.utils.config.get_aws_region", lambda: "us-east-1")
    assert ob.publish_alert(
        "bad token=SUBJTOK\nline",
        "url ?X-Amz-Signature=SIG1\nsecond line\u200b",
        "arn:x",
    )
    assert "SUBJTOK" not in sent["Subject"] and "\n" not in sent["Subject"]
    assert sent["Subject"].startswith("bad token=") and sent["Subject"].endswith(
        " line"
    )
    assert "SIG1" not in sent["Message"]
    assert "\n" in sent["Message"] and "\u200b" not in sent["Message"]
