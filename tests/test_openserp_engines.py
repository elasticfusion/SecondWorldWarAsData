"""The engines every pipeline search asks, as a person approved them (src/utils/openserp_engines.py,
scripts/approve_openserp_engines.py; owner 2026-12-14: "promote only if a human says go").
"""

import json

import pytest

import src.enrichment.openserp_enrichment as enr
from src.utils import openserp_engines as oe


class _Table:
    name = "dev-wwii-api-cache"

    def __init__(self, rows=None, fail=None):
        self.rows = dict(rows or {})
        self.fail = fail
        self.reads = 0
        self.transactions = []
        self.meta = type("M", (), {"client": self})()

    def get_item(self, Key):
        self.reads += 1
        if self.fail:
            raise self.fail
        row = self.rows.get(Key["cache_key"])
        return {"Item": dict(row)} if row else {}

    def transact_write_items(self, TransactItems):
        self.transactions.append(TransactItems)
        upd = TransactItems[0]["Update"]
        row = self.rows.get(upd["Key"]["cache_key"]["S"], {})
        vals = upd["ExpressionAttributeValues"]
        if row.get("fingerprint") != vals[":fp"]["S"] or row.get("status") != "pending":
            raise RuntimeError("TransactionCanceledException")
        row.update(status=vals[":s"]["S"], decided_by=vals[":w"]["S"])
        for w in TransactItems[1:]:
            item = {k: v["S"] for k, v in w["Put"]["Item"].items()}
            self.rows[item["cache_key"]] = item


@pytest.fixture
def table(monkeypatch):
    t = _Table()
    monkeypatch.setattr(oe, "_table", lambda: t)
    oe.forget()
    yield t
    oe.forget()


def _approve(t, engines):
    t.rows[oe.APPROVED_KEY] = {
        "cache_key": oe.APPROVED_KEY,
        "engines": json.dumps(engines),
    }


def test_unknown_engines_and_kinds_are_dropped():
    raw = json.dumps(
        {"search": ["Bing", "bing", "evil;rm"], "image": "bing", "x": ["google"]}
    )
    assert oe.parse_engines(raw) == {"search": ["bing"]}
    assert oe.parse_engines("not json") == {} and oe.parse_engines(None) == {}


def test_each_kind_sends_its_approved_engines_and_none_sends_nothing(table):
    assert oe.approved_engines("search") == ""  # nothing approved: all enabled engines
    oe.forget()
    _approve(table, {"search": ["google", "bing"], "image": ["bing"]})
    assert oe.approved_engines("search") == "google,bing"
    assert oe.approved_engines("image") == "bing"


def test_the_row_is_read_at_most_every_refresh(table):
    _approve(table, {"search": ["bing"]})
    clock = [1000.0]
    oe.approved_engines("search", now=lambda: clock[0])
    oe.approved_engines("image", now=lambda: clock[0] + 10)
    assert table.reads == 1
    _approve(table, {"search": ["ecosia"]})
    clock[0] += oe.REFRESH_S
    assert (
        oe.approved_engines("search", now=lambda: clock[0]) == "ecosia"
        and table.reads == 2
    )


def test_an_unreadable_row_keeps_the_last_good_set_and_is_said(table, monkeypatch):
    said = []
    monkeypatch.setattr(
        oe, "observe_warn_counted", lambda *a, **k: said.append(k["note"])
    )
    _approve(table, {"search": ["bing"]})
    oe.approved_engines("search", now=lambda: 1.0)
    table.fail = RuntimeError("throttled")
    assert oe.approved_engines("search", now=lambda: 1.0 + oe.REFRESH_S) == "bing"
    assert said and "dynamodb:GetItem" in said[0]


def test_every_search_request_carries_the_approved_engines_for_its_kind(monkeypatch):
    got = {"search": "google,bing", "image": "bing"}
    monkeypatch.setattr(oe, "approved_engines", lambda kind: got[kind])
    assert enr._query_params("q", 5, 0)["engines"] == "google,bing"
    assert enr._query_params("q", 5, 0, images=True)["engines"] == "bing"
    got.update(search="")
    assert "engines" not in enr._query_params("q", 5, 0)


def test_the_engines_are_not_part_of_the_search_cache_key():
    """A change of engines never re-sends a cached search."""
    assert enr._search_key("q", 5, 0, False) == enr._search_key("q", 5, 0, False)
    assert "engines" not in enr._search_key("q", 5, 0, True)[1]


# --- the decision ------------------------------------------------------------------------------


class _Ecr:
    """ECR with tags -> digests; put_image moves a tag."""

    class exceptions:
        class ImageAlreadyExistsException(Exception):
            pass

    def __init__(self, tags):
        self.tags = dict(tags)
        self.puts = []

    def batch_get_image(self, repositoryName, imageIds):
        ref = imageIds[0]
        digest = ref.get("imageDigest") or self.tags.get(ref.get("imageTag"))
        if not digest:
            return {"images": []}
        return {"images": [{"imageManifest": "{}", "imageId": {"imageDigest": digest}}]}

    def put_image(self, **kw):
        self.puts.append((kw["imageTag"], kw["imageDigest"]))
        self.tags[kw["imageTag"]] = kw["imageDigest"]


OLD, NEW = "sha256:" + "0" * 64, "sha256:" + "9" * 64
CAND = {"repo": "wwii-openserp", "digest": NEW, "version": "v1-wwii-x", "head": "abc"}


def _pending(t, candidate=None, engines=None):
    t.rows[oe.PROPOSAL_KEY] = {
        "cache_key": oe.PROPOSAL_KEY,
        "status": "pending",
        "fingerprint": "abc123",
        "engines": json.dumps(engines or {"search": ["bing"], "image": ["bing"]}),
        "candidate": json.dumps(candidate or {}),
        "report": "s3://b/r.md",
    }


def test_go_promotes_the_candidate_then_records_the_engines(table):
    _pending(table, CAND)
    ecr = _Ecr({"dev-latest": OLD, "v1-wwii-x": NEW})
    done = oe.decide(True, "dave", ecr=ecr)
    assert ecr.puts == [("rollback-previous", OLD), ("dev-latest", NEW)]
    assert table.rows[oe.PROPOSAL_KEY]["status"] == "approved"
    approved = table.rows[oe.APPROVED_KEY]
    assert json.loads(approved["engines"]) == {"search": ["bing"], "image": ["bing"]}
    assert approved["approved_by"] == "dave" and approved["fingerprint"] == "abc123"
    assert done["rolled_back_from"] == OLD


def test_a_retried_go_keeps_the_real_rollback_image(table):
    """dev-latest already moved by a --go whose transaction failed: the retry must not make
    rollback-previous the candidate itself."""
    _pending(table, CAND)
    ecr = _Ecr({"dev-latest": NEW, "rollback-previous": OLD, "v1-wwii-x": NEW})
    done = oe.decide(True, "dave", ecr=ecr)
    assert ecr.tags["rollback-previous"] == OLD and done["rolled_back_from"] == OLD


@pytest.mark.parametrize(
    "candidate, tags, why",
    [
        (dict(CAND, repo="evil-repo"), {"v1-wwii-x": NEW}, "repository"),
        (CAND, {"v1-wwii-x": OLD}, "not the tested"),  # the tag moved since the test
        (dict(CAND, digest=""), {}, "digest"),
    ],
)
def test_a_candidate_that_is_not_the_tested_image_is_refused(
    table, candidate, tags, why
):
    _pending(table, candidate)
    ecr = _Ecr(tags)
    with pytest.raises(oe.DecisionError, match=why):
        oe.decide(True, "dave", ecr=ecr)
    assert not ecr.puts and table.rows[oe.PROPOSAL_KEY]["status"] == "pending"


def test_go_is_refused_when_a_kind_has_no_engine(table):
    _pending(table, engines={"search": ["bing"], "image": []})
    with pytest.raises(oe.DecisionError, match="no working engine for image"):
        oe.decide(True, "dave")
    assert not table.transactions


class _R:
    def __init__(self, code, text=""):
        self.status_code, self.text = code, text

    def json(self):
        return [{"url": "https://a.example/x", "title": "q", "description": "q"}]


def _searches(monkeypatch, answer):
    monkeypatch.setattr(oe, "approved_engines", lambda kind: "yandex")
    sent, said, refused = [], [], []

    def fetch(*a, params, **k):
        sent.append(dict(params))
        return answer(params)

    monkeypatch.setattr("src.utils.fetch_provenance.recorded_fetch", fetch)
    monkeypatch.setattr(enr, "observe_warn_counted", lambda *a, **k: said.append(k))
    monkeypatch.setattr(enr, "_degraded", lambda *a: False)
    monkeypatch.setattr(oe, "refuse", lambda kind: refused.append(kind))
    return sent, said, refused


def test_an_approval_no_service_engine_matches_falls_back_to_all(monkeypatch):
    """OpenSERP's 400 "no valid search engines": asked again without, and not sent again."""
    no_engines = '{"reason":"no_engines","message":"no valid search engines specified"}'
    sent, said, refused = _searches(
        monkeypatch,
        lambda p: _R(400, no_engines) if "engines" in p else _R(200),
    )
    enr._live_search("q", "http://o", 5, 0, {"rate_limit_seconds": 0}, images=True)
    assert [p.get("engines") for p in sent] == ["yandex", None]
    assert refused == ["image"] and "re-enable" in said[0]["note"]


def test_any_other_400_is_not_asked_again(monkeypatch):
    sent, _, refused = _searches(monkeypatch, lambda p: _R(400, "bad query"))
    with pytest.raises(enr._SearchFailed):
        enr._live_search("q", "http://o", 5, 0, {"rate_limit_seconds": 0})
    assert len(sent) == 1 and not refused


def test_a_refused_set_is_not_sent_until_the_next_refresh(table):
    _approve(table, {"search": ["yandex"], "image": ["bing"]})
    t = [100.0]
    assert oe.approved_engines("search", now=lambda: t[0]) == "yandex"
    oe.refuse("search", now=lambda: t[0])
    assert oe.approved_engines("search", now=lambda: t[0] + 1) == ""
    assert oe.approved_engines("image", now=lambda: t[0] + 1) == "bing"
    t[0] += oe.REFRESH_S + 1
    assert oe.approved_engines("search", now=lambda: t[0]) == "yandex"


def test_no_go_changes_nothing_but_the_proposal(table):
    _pending(table, CAND)
    ecr = _Ecr({"dev-latest": OLD, "v1-wwii-x": NEW})
    oe.decide(False, "dave", ecr=ecr)
    assert not ecr.puts
    assert table.rows[oe.PROPOSAL_KEY]["status"] == "rejected"
    assert oe.APPROVED_KEY not in table.rows
    assert len(table.transactions[0]) == 1  # the proposal update only


def test_a_proposal_replaced_meanwhile_is_not_decided_unseen(table):
    _pending(table)
    real_get = table.get_item

    def get_then_replace(Key):
        row = real_get(Key)
        table.rows[oe.PROPOSAL_KEY] = dict(
            table.rows[oe.PROPOSAL_KEY], fingerprint="new999"
        )
        return row

    table.get_item = get_then_replace
    with pytest.raises(oe.DecisionError, match="replaced"):
        oe.decide(True, "dave")
    assert oe.APPROVED_KEY not in table.rows


def test_nothing_pending_is_refused(table):
    with pytest.raises(oe.DecisionError, match="no pending proposal"):
        oe.decide(True, "dave")


def test_the_script_shows_decides_and_reports_a_refusal(table, capsys, monkeypatch):
    import importlib

    script = importlib.import_module("scripts.approve_openserp_engines")
    assert script.main(["--go"]) == 2  # nothing pending
    assert "no pending proposal" in capsys.readouterr().err
    _pending(table)
    assert script.main(["--show"]) == 0
    assert "status: pending" in capsys.readouterr().out
    assert script.main(["--go"]) == 0
    assert "Go recorded" in capsys.readouterr().out
