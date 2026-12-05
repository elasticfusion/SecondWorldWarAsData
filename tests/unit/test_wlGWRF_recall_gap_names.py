"""WRF: recall-gap name resolution for "Surname, Given", suffixes and multi-word surnames."""

import pytest

from src.extraction import recall_gap as rg


def _gaps(text, name, aliases=None):
    person = {"name": name, "aliases": aliases or []}
    return rg.detect_recall_gaps(text, [person])


@pytest.mark.parametrize(
    "mention_text,name",
    [
        ("General Patton arrived.", "Patton, George S."),
        ("General George Patton arrived.", "Patton, George S."),
        ("General Patton arrived.", "George Patton Jr"),
        ("General Patton arrived.", "George S. Patton, Jr."),
        ("General Montgomery arrived.", "Bernard Montgomery of Alamein"),
        ("General Bernard Montgomery arrived.", "Montgomery of Alamein, Bernard"),
    ],
)
def test_name_forms_resolve(mention_text, name):
    assert _gaps(mention_text, name) == []


def test_given_name_disagreement_still_a_gap():
    assert _gaps("General John Smith spoke.", "Smith, Walter") != []
    assert _gaps("General John Smith spoke.", "Walter Smith") != []


def test_unrelated_name_is_a_gap():
    assert _gaps("General Patton arrived.", "Omar Bradley") != []


def test_non_name_phrase_not_a_gap():
    assert _gaps("Major Offensive began.", "Omar Bradley") == []
