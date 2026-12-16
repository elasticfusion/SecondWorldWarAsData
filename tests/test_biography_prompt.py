"""TODO "Biography provenance" item 4 (owner 2026-12-15): Andrew B. Cunningham's cached Wikipedia
extraction (S3/DynamoDB, read 2026-12-15) shows a PROMPT miss, not a parse miss. The text sent
named "Admiral of the Fleet", the Royal Navy, the Mediterranean Fleet, a destroyer, Stubbington
House School and the training ship Britannia, and Grok's answer had no ranks, units_served or
education: the schema's only examples were US ones. The rules now ask for every rank of any
service, every unit / ship / fleet / command, and every school, with non-US examples."""

from src.utils.prompt_loader import load_prompt, render_prompt


def _rules() -> str:
    rules = load_prompt("biography")["rules"]
    assert all(
        isinstance(r, str) for r in rules
    )  # a "key: value" rule parsed as a mapping
    return "\n".join(rules)


def test_ranks_units_and_schools_of_any_service_are_asked_for():
    rules = _rules()
    for field, example in (
        ("ranks", "Admiral of the Fleet"),
        ("units_served", "Mediterranean Fleet"),
        ("education", "Stubbington House School"),
    ):
        line = next(r for r in rules.splitlines() if r.startswith(f"{field} - "))
        assert example in line


def test_the_rules_reach_the_rendered_prompt():
    prompt = render_prompt(
        "biography",
        person_name="Andrew B. Cunningham",
        source_name="Wikipedia",
        text="t",
    )
    assert "not only US ones" in prompt and "training ship" in prompt
    assert "{'role_type" not in prompt  # was sent to Grok as a Python dict


def test_no_prompt_sends_a_rule_as_a_python_dict():
    """A YAML rule "- Key: value" parses as a mapping and was sent as "{'Key': 'value'}" (found in
    casualties, dates, logistics, people, people_groups and supplemental): every rule of every
    prompt is rendered as text (owner 2026-12-16, "fix them")."""
    from pathlib import Path

    from src.utils.prompt_loader import LOCAL_PROMPTS_DIR, rule_lines

    for f in sorted(Path(LOCAL_PROMPTS_DIR).glob("*.yaml")):
        rules = (load_prompt(f.stem) or {}).get("rules") or []
        text = "\n".join(line for r in rules for line in rule_lines(r))
        assert "{'" not in text, f.stem


def test_a_mapping_rule_reads_as_its_author_wrote_it():
    from src.utils.prompt_loader import rule_lines

    assert rule_lines({"Type values": "wounded, killed"}) == [
        "- Type values: wounded, killed"
    ]
    assert rule_lines({"Severity calibration": [{"critical": "halted"}, "plain"]}) == [
        "- Severity calibration:",
        "  - critical: halted",
        "  - plain",
    ]
    assert rule_lines("text") == ["- text"]
    assert rule_lines({"Empty": None}) == ["- Empty:"]
    assert rule_lines({"Nested": {"a": "b"}}) == ["- Nested:", "  - a: b"]
