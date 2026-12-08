"""A person whose education entry has no institution is still valid and saved (2026-12-08:
werner_ostendorff.json was refused: Person.biographical_profile.education.0.institution None).
"""


def test_education_without_an_institution_is_valid():
    from src.extraction.people import Education

    e = Education.model_validate({"institution": None, "degree": "law", "year": "1912"})
    assert e.institution is None and e.degree == "law"


def test_the_model_agrees_with_the_people_schema():
    from src.schemas.people_output import PEOPLE_OUTPUT_SCHEMA

    item = PEOPLE_OUTPUT_SCHEMA["properties"]["biographical_profile"]["properties"][
        "education"
    ]["items"]
    assert "null" in item["properties"]["institution"]["type"]
