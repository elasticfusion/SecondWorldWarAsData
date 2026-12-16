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
