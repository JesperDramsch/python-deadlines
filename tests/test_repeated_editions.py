"""A series with several editions in one year under one name.

PyCon China 2026 ran in Shanghai and in Shenzhen, both as ``PyCon China``.
``load_conferences`` indexes the YAML frame by conference name, so the
importers' year loop saw a repeated label and crashed in
``ensure_conference_strings``. These tests pin the fix: such editions are held
out of the merge and written back unchanged, and remote rows with their name
are dropped.
"""

import sys
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.append(str(Path(__file__).parent.parent / "utils"))

from tidy_conf.interactive_merge import fuzzy_match
from tidy_conf.interactive_merge import hold_out_repeated_editions
from tidy_conf.interactive_merge import merge_conferences
from tidy_conf.validation import ensure_conference_strings


def yaml_frame() -> pd.DataFrame:
    """Editions of 2026 indexed by name, as load_conferences builds them."""
    return pd.DataFrame(
        {
            "conference": ["PyCon China", "PyCon China", "EuroPython"],
            "year": [2026, 2026, 2026],
            "link": ["https://cn.pycon.org/2026/"] * 2 + ["https://ep2026.europython.eu/"],
            "cfp": ["TBA", "TBA", "2026-02-01 23:59:00"],
            "place": ["Shanghai, China", "Shenzhen, China", "Kraków, Poland"],
            "start": ["2026-09-05", "2026-09-13", "2026-07-13"],
            "end": ["2026-09-05", "2026-09-13", "2026-07-19"],
        },
    ).set_index("conference", drop=False)


def remote_frame() -> pd.DataFrame:
    """Remote editions of 2026, one with the repeated name in another case."""
    return pd.DataFrame(
        {
            "conference": ["pycon china", "EuroPython", "PyCon Kenya"],
            "year": [2026, 2026, 2026],
            "link": ["https://cn.pycon.org/2026/", "https://ep2026.europython.eu/", "https://pycon.ke/"],
            "cfp": ["2026-06-30 23:59:00", "2026-02-01 23:59:00", "TBA"],
            "place": ["Shanghai, China", "Kraków, Poland", "Nairobi, Kenya"],
            "start": ["2026-09-05", "2026-07-13", "2026-10-01"],
            "end": ["2026-09-05", "2026-07-19", "2026-10-02"],
        },
    )


class TestHoldOutRepeatedEditions:
    """hold_out_repeated_editions on its own."""

    def test_repeated_names_are_held_out(self) -> None:
        """Both editions are held out, the other series stays."""
        yml, _, held = hold_out_repeated_editions(yaml_frame(), remote_frame())

        assert list(yml["conference"]) == ["EuroPython"]
        assert sorted(held["place"]) == ["Shanghai, China", "Shenzhen, China"]

    def test_remote_rows_with_the_name_are_dropped_ignoring_case(self) -> None:
        """A remote row cannot be assigned to one of the editions."""
        _, remote, _ = hold_out_repeated_editions(yaml_frame(), remote_frame())

        assert sorted(remote["conference"]) == ["EuroPython", "PyCon Kenya"]

    def test_unique_names_pass_through(self) -> None:
        """Without a repeated name nothing changes."""
        df_yml = yaml_frame().iloc[[0, 2]]
        yml, remote, held = hold_out_repeated_editions(df_yml, remote_frame())

        assert yml.equals(df_yml)
        assert remote.equals(remote_frame())
        assert held.empty

    def test_no_row_is_lost(self) -> None:
        """Every YAML edition is either merged or held out."""
        df_yml = yaml_frame()
        yml, _, held = hold_out_repeated_editions(df_yml, remote_frame())

        assert len(yml) + len(held) == len(df_yml)


def test_ensure_conference_strings_with_a_repeated_label() -> None:
    """A repeated index label no longer makes label access return a Series."""
    df = yaml_frame()
    df.iloc[2, df.columns.get_loc("conference")] = 2026

    result = ensure_conference_strings(df, "YAML")

    assert list(result["conference"]) == ["PyCon China", "PyCon China", "2026"]


@pytest.mark.usefixtures("mock_title_mappings")
def test_year_loop_keeps_both_editions() -> None:
    """The steps the importers run for one year, ending with both editions."""
    yml, remote, held = hold_out_repeated_editions(yaml_frame(), remote_frame())

    with patch("tidy_conf.interactive_merge.query_yes_no", return_value=False):
        df_merged, df_remote, _ = fuzzy_match(yml, remote)
        df_merged = df_merged.drop(["conference"], axis=1)
        df_merged = merge_conferences(df_merged, df_remote)

    result = pd.concat([held, df_merged], ignore_index=True)

    assert sorted(result["conference"]) == ["EuroPython", "PyCon China", "PyCon China", "PyCon Kenya"]
    china = result[result["conference"] == "PyCon China"]
    assert sorted(china["place"]) == ["Shanghai, China", "Shenzhen, China"]
    assert set(china["cfp"]) == {"TBA"}
