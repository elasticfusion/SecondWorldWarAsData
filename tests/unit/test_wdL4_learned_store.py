"""L4: the learned equipment-alias store is durable, shared, never wiped, first-wins."""

import json
import threading

import pytest

import src.extraction.equipment_disambiguation as ed


class _FakeS3:
    """Just enough S3: get_object / put_object with If-Match / If-None-Match."""

    class _Err(Exception):
        def __init__(self, code):
            self.response = {"Error": {"Code": code}}

    def __init__(self):
        self.obj = None
        self.n = 0
        self.before_put = None

    def get_object(self, Bucket, Key):
        if self.obj is None:
            raise self._Err("NoSuchKey")
        body = self.obj
        return {
            "Body": type("B", (), {"read": lambda s: body})(),
            "ETag": f'"{self.n}"',
        }

    def put_object(
        self, Bucket, Key, Body, ContentType=None, IfMatch=None, IfNoneMatch=None
    ):
        if self.before_put:
            hook, self.before_put = self.before_put, None
            hook()
        if IfNoneMatch and self.obj is not None:
            raise self._Err("PreconditionFailed")
        if IfMatch and IfMatch != f'"{self.n}"':
            raise self._Err("PreconditionFailed")
        self.obj = Body
        self.n += 1
        return {"ETag": f'"{self.n}"'}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(ed, "_LEARNED_CACHE", None)
    monkeypatch.setattr(ed, "_CACHE", {})
    monkeypatch.setattr(ed, "_LEARNED_PATH", tmp_path / "config" / "learned.yaml")
    monkeypatch.setattr(ed, "_SUGGESTIONS_PATH", tmp_path / "sugg.jsonl")
    monkeypatch.delenv("S3_BUCKET", raising=False)


def _res(name="M4A2 Sherman", variant="M4 Sherman"):
    return {
        "canonical_name": name,
        "nationality_of_origin": "USA",
        "equivalents": ["M4A2"],
        "identity_source": "grok_disambiguation",
        "variant_of": variant,
        "distinguishing_features": "diesel",
        "lineage_source": "grok_disambiguation",
    }


def test_bad_yaml_is_not_wiped(tmp_path):
    ed._LEARNED_PATH.parent.mkdir(parents=True)
    ed._LEARNED_PATH.write_text("learned: [unclosed", encoding="utf-8")
    with pytest.raises(ed.LearnedStoreUnreadable):
        ed._persist_learned("sherman v", _res())
    assert ed._LEARNED_PATH.read_text() == "learned: [unclosed"
    # a lookup serves the raw name, uncached, and does not call Grok
    out = ed.resolve_designation("Zzz Tank 9", grok_client=object())
    assert out["identity_source"] == "raw" and "zzz tank 9" not in ed._CACHE


def test_local_persist_roundtrip_first_wins_and_provenance():
    first = ed._persist_learned("sherman v", _res())
    second = ed._persist_learned("sherman v", _res(name="Other"))
    assert second == first and first["canonical_name"] == "M4A2 Sherman"
    assert first["learned_from"]["source"] == "grok_disambiguation"
    assert "learned_from" in ed._read_store()[0]["sherman v"]
    assert not list(ed._LEARNED_PATH.parent.glob("*.tmp"))


def test_s3_store_conditional_and_merges_concurrent_task(monkeypatch):
    s3 = _FakeS3()
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (s3, "b"))

    def other_task():  # another ECS task learns a different key between our read and put
        s3.obj = json.dumps({"learned": {"tiger": _res("Tiger I", "Tiger")}}).encode()
        s3.n += 1

    ed._persist_learned("first", _res())  # creates the object (If-None-Match)
    s3.before_put = other_task
    ed._persist_learned("sherman v", _res())
    stored = json.loads(s3.obj)["learned"]
    assert {"tiger", "sherman v"} <= set(stored)  # the other task's entry survived


def test_s3_unreadable_store_is_never_overwritten(monkeypatch):
    s3 = _FakeS3()
    s3.obj = b"{not json or yaml: ["
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (s3, "b"))
    with pytest.raises(ed.LearnedStoreUnreadable):
        ed._persist_learned("k", _res())
    assert s3.obj == b"{not json or yaml: ["


def test_s3_read_error_other_than_missing_is_unreadable(monkeypatch):
    class Boom(_FakeS3):
        def get_object(self, **k):
            raise self._Err("AccessDenied")

    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (Boom(), "b"))
    with pytest.raises(ed.LearnedStoreUnreadable):
        ed._load_learned()


def test_persist_failure_is_alerted_and_entry_returned(monkeypatch):
    alerts = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: alerts.append(a[1])
    )
    monkeypatch.setattr(
        ed, "_store_entry_local", lambda *a: (_ for _ in ()).throw(OSError("disk"))
    )
    entry = ed._persist_learned("k", _res())
    assert entry["canonical_name"] == "M4A2 Sherman"
    assert alerts == ["learned_persist_failed"]


@pytest.mark.parametrize("conf", [None, "abc", True])
def test_null_confidence_is_missing_not_a_crash(monkeypatch, conf):
    alerts = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: alerts.append(a[1])
    )
    assert ed._confidence({"confidence": conf}, "x") is None
    assert alerts == ["confidence_unusable"]
    assert ed._confidence({"confidence": "0.7"}, "x") == 0.7
    assert ed._confidence({}, "x") == ed._DEFAULT_CONFIDENCE


def test_suggestions_parallel_appends_are_whole_lines():
    ts = [
        threading.Thread(target=ed._write_suggestion, args=(f"r{i}", _res()))
        for i in range(20)
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    lines = ed._SUGGESTIONS_PATH.read_text().splitlines()
    assert len(lines) == 20 and all(json.loads(x)["canonical_name"] for x in lines)


def test_suggestion_failure_is_counted(monkeypatch, tmp_path):
    alerts = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: alerts.append(a[1])
    )
    (tmp_path / "blocker").write_text("x")
    monkeypatch.setattr(ed, "_SUGGESTIONS_PATH", tmp_path / "blocker" / "s.jsonl")
    ed._write_suggestion("r", _res())
    assert alerts == ["suggestion_write_failed"]


def _grok_answer(**over):
    return {"canonical_name": "M4A2 Sherman", "confidence": 0.9, **over}


@pytest.mark.parametrize(
    "over, alert",
    [
        ({"confidence": None}, "confidence_unusable"),
        ({"confidence": "junk"}, "confidence_unusable"),
        ({"canonical_name": "x" * 201}, "grok_answer_not_stored"),
        ({"equivalents": ["a"] * 21}, "grok_answer_not_stored"),
        ({"equivalents": ["y" * 201]}, "grok_answer_not_stored"),
    ],
)
def test_unusable_or_oversize_answer_is_served_but_never_persisted(
    monkeypatch, over, alert
):
    alerts = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: alerts.append(a[1])
    )
    persisted = []
    monkeypatch.setattr(ed, "_persist_learned", lambda *a, **k: persisted.append(a))
    monkeypatch.setattr(ed, "_write_suggestion", lambda *a, **k: persisted.append(a))
    out = ed._keep_grok_answer("n", "n", _grok_answer(**over), object())
    assert out["canonical_name"] == over.get("canonical_name", "M4A2 Sherman")
    assert out["_uncached"] is True
    assert persisted == []
    assert alert in alerts


def test_long_designation_key_is_not_persisted(monkeypatch):
    monkeypatch.setattr("src.utils.observe.observe_warn_counted", lambda *a, **k: None)
    persisted = []
    monkeypatch.setattr(ed, "_persist_learned", lambda *a, **k: persisted.append(a))
    out = ed._keep_grok_answer("n", "k" * 201, _grok_answer(), object())
    assert out["_uncached"] and persisted == []


def test_good_answer_is_still_persisted(monkeypatch):
    persisted = []
    monkeypatch.setattr(
        ed, "_persist_learned", lambda *a, **k: persisted.append(a) or a[1]
    )
    monkeypatch.setattr(ed, "_write_suggestion", lambda *a, **k: None)
    out = ed._keep_grok_answer("n", "n", _grok_answer(), object())
    assert "_uncached" not in out and len(persisted) == 1
