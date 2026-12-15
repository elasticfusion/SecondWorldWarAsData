"""PV P14: every membership answer is recorded (when/model/RequestID); NO/UNKNOWN are not re-asked."""

from unittest import mock

from src.extraction.title_memberships import (
    enrich_title_memberships,
    validate_membership_dates,
)


def _person():
    p = {
        "name": "John Smith",
        "biographical_profile": {"aliases": ["Representative John Smith (R-NJ)"]},
        "event_mentions": [{"date": "1943-06"}],
    }
    enrich_title_memberships(p)
    return p


class Grok:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def _get_model(self, kind):
        return "grok-test"

    def chat_completion(self, prompt):
        self.calls.append(prompt)
        for key, ans in self.answers.items():
            if key in prompt:
                return ans
        return "UNKNOWN"


def _affs(p):
    return {a["group"]: a for a in p["biographical_profile"]["group_affiliations"]}


def test_every_answer_is_recorded_with_time_model_and_request_id():
    p, g = _person(), Grok({"House of Representatives": "YES", "New Jersey": "NO"})
    assert validate_membership_dates(p, g) == 1
    a = _affs(p)
    for grp, ans, verified in (
        ("House of Representatives", "YES", True),
        ("New Jersey", "NO", False),
        ("Republican Party", "UNKNOWN", False),
    ):
        assert a[grp]["date_verified"] is verified
        assert a[grp]["check_answer"] == ans
        assert a[grp]["checked_at"].startswith("20")
        assert a[grp]["check_model"] == "grok-test"
        # "default" is not request-bound: nothing echoed an id, so no local hash is stored
        assert "check_request_id" not in a[grp]


def test_no_and_unknown_are_not_asked_again_on_the_next_run():
    p, g = _person(), Grok({"House of Representatives": "YES", "New Jersey": "NO"})
    validate_membership_dates(p, g)
    asked = len(g.calls)
    assert asked == 3
    assert validate_membership_dates(p, g) == 0
    assert len(g.calls) == asked


def test_error_and_unusable_reply_record_nothing_and_are_asked_again():
    p = _person()

    class Down:
        def chat_completion(self, prompt):
            raise RuntimeError("503")

    with mock.patch("src.utils.observe.observe_warn_counted") as warn:
        assert validate_membership_dates(p, Down()) == 0
    assert warn.call_args.args[:2] == ("title_memberships", "check_failed")
    assert all("checked_at" not in a for a in _affs(p).values())

    g = Grok({"": "NOT SURE"})  # unusable twice (first word NOT)
    g.answers = {"John": "NOT SURE"}
    validate_membership_dates(p, g)
    assert all("checked_at" not in a for a in _affs(p).values())
    g2 = Grok({"John": "YES"})
    assert validate_membership_dates(p, g2) == 3


def test_checked_at_uses_the_shared_clock():
    p, g = _person(), Grok({})
    with mock.patch(
        "src.extraction.title_memberships.utc_now_iso", return_value="T-NOW"
    ):
        validate_membership_dates(p, g)
    assert all(a["checked_at"] == "T-NOW" for a in _affs(p).values())
