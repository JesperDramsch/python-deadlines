"""Tests for tidy_conf.decisions: the maintainer's decisions register."""

import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent / "utils"))

from tidy_conf.decisions import DECISIONS_PATH
from tidy_conf.decisions import active
from tidy_conf.decisions import load_decisions

ENTRY = """\
  - kind: {kind}
    date: 2026-10-21
    source: https://github.com/JesperDramsch/python-deadlines/pull/514#issuecomment-1
    note: Retire it.
"""


def write(tmp_path, text):
    path = tmp_path / "decisions.yml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_repository_register_loads():
    assert load_decisions(DECISIONS_PATH)


def test_missing_file_is_an_empty_register(tmp_path):
    assert load_decisions(tmp_path / "missing.yml") == {}


def test_loads_dates_as_dates(tmp_path):
    path = write(tmp_path, "PyCon MEA:\n" + ENTRY.format(kind="retired") + "    revisit: 2027-01-01\n")

    (found,) = load_decisions(path)["PyCon MEA"]

    assert found["date"] == date(2026, 10, 21)
    assert found["revisit"] == date(2027, 1, 1)


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("PyCon MEA:\n" + ENTRY.format(kind="gone"), "kind 'gone'"),
        ("PyCon MEA:\n  - kind: retired\n    date: 2026-10-21\n", "missing source"),
        ("PyCon MEA:\n" + ENTRY.format(kind="retired") + "    revisit: soon\n", "revisit is not"),
        ("PyCon MEA:\n" + ENTRY.format(kind="retired") + "    colour: red\n", "unknown fields colour"),
        ("PyCon MEA:\n" + ENTRY.format(kind="retired") + "    year: next\n", "year is not"),
        ("PyCon MEA: []\n", "non-empty list"),
        ("Web Summer Camp:\n" + ENTRY.format(kind="retired") + "PyCon MEA:\n" + ENTRY.format(kind="retired"), "sorted"),
        ("PyCon MEA:\n  - kind: [\n", "not valid YAML"),
        ("- PyCon MEA\n", "expected a mapping"),
    ],
)
def test_rejects_a_broken_register(tmp_path, text, problem):
    with pytest.raises(ValueError, match="(?s)" + problem.replace("'", ".")):
        load_decisions(write(tmp_path, text))


def test_sorted_order_ignores_accents_and_case(tmp_path):
    ivoire = "PyCon C\u00f4te d\u2019Ivoire"
    text = f"{ivoire}:\n" + ENTRY.format(kind="answer") + "PyCon mini Shizuoka:\n" + ENTRY.format(kind="in-scope")

    assert list(load_decisions(write(tmp_path, text))) == [ivoire, "PyCon mini Shizuoka"]


@pytest.mark.parametrize(("revisit", "expected"), [(None, True), (date(2026, 12, 8), True), (date(2026, 12, 7), False)])
def test_active_until_the_revisit_date(revisit, expected):
    found = {"kind": "retired"} if revisit is None else {"kind": "retired", "revisit": revisit}

    assert active(found, date(2026, 12, 7)) is expected
