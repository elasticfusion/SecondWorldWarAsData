"""Joint commands (owner 2026-12-16): member nations and commanders + deputies with a source per
value (src/extraction/enrich_groups)."""

from src.extraction import enrich_groups as eg


def test_the_prompt_asks_for_member_nations_joint_and_commanders_with_role_and_source():
    for want in (
        "joint",
        "member_countries",
        "ISO 3166-1 alpha-3 codes",
        '"role": "commander" or "deputy"',
        "source_url",
        "null when the body is joint",
    ):
        assert want in eg.PROMPT


def test_each_officer_keeps_his_role_and_a_wikipedia_source_or_is_labelled_unsourced():
    e = {"commanding_officers": [
        {"name": "Arthur Tedder", "role": "Commander", "source_url": "https://en.wikipedia.org/wiki/Arthur_Tedder"},
        {"name": "Ira Eaker", "role": "deputy", "source_url": "https://evil.example/x"},
        {"name": "No Source", "role": None},
        "junk",
    ]}  # fmt: skip
    assert eg._clean_commanding_officers(e) == 2
    a, b, c, _ = e["commanding_officers"]
    assert (
        a["role"] == "commander"
        and a["source_url"].endswith("Arthur_Tedder")
        and "source_label" not in a
    )
    assert (
        b["source_url"] is None
        and b["source_label"] == "unsourced"
        and b["role"] == "deputy"
    )
    assert c["role"] is None and c["source_label"] == "unsourced"


def test_not_a_list_is_left_alone():
    assert eg._clean_commanding_officers({"commanding_officers": None}) == 0
    assert eg._clean_commanding_officers(None) == 0
    assert eg._clean_commanding_officers("x") == 0


def test_a_joint_body_with_no_nationality_does_not_contradict_the_record():
    ok, _ = eg._enrichment_agrees(
        {"nationality": "GBR"},
        {"nationality": None, "joint": True, "member_countries": ["USA", "GBR"]},
    )
    assert ok
