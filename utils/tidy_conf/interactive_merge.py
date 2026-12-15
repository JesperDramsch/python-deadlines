"""Interactive merge module for conference data synchronization.

Merge Strategy:
- YAML is the source of truth for existing conferences
- Remote data (CSV/ICS) enriches YAML with new information
- Conflicts are resolved by preferring YAML values, with user prompts for ambiguous cases
- All operations are logged to MergeReport for tracking and debugging
"""

import contextlib
import logging
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pandas as pd
import yaml
from thefuzz import fuzz
from thefuzz import process

try:
    from tidy_conf.countries import normalize_place
    from tidy_conf.schema import get_schema
    from tidy_conf.titles import normalize_conference_name
    from tidy_conf.titles import tidy_df_names
    from tidy_conf.utils import fold_name
    from tidy_conf.utils import query_yes_no
    from tidy_conf.validation import MergeRecord
    from tidy_conf.validation import MergeReport
    from tidy_conf.validation import ensure_conference_strings
    from tidy_conf.validation import log_dataframe_state
    from tidy_conf.validation import validate_merge_inputs
    from tidy_conf.yaml import load_title_mappings
    from tidy_conf.yaml import update_title_mappings
except ImportError:
    from .countries import normalize_place
    from .schema import get_schema
    from .titles import normalize_conference_name
    from .titles import tidy_df_names
    from .utils import fold_name
    from .utils import query_yes_no
    from .validation import MergeRecord
    from .validation import MergeReport
    from .validation import ensure_conference_strings
    from .validation import log_dataframe_state
    from .validation import validate_merge_inputs
    from .yaml import load_title_mappings
    from .yaml import update_title_mappings

# Configuration for fuzzy matching
FUZZY_MATCH_THRESHOLD = 90  # Minimum score to consider a fuzzy match
EXACT_MATCH_THRESHOLD = 100  # Score for exact matches

# Merge strategy configuration
MERGE_STRATEGY = {
    "source_of_truth": "yaml",  # YAML is authoritative for existing data
    "remote_enriches": True,  # Remote data can add new fields
    "prefer_non_tba": True,  # Prefer actual values over TBA/TBD
    "log_conflicts": True,  # Log all conflict resolutions
}


def is_identical_name(s1: str, s2: str) -> bool:
    """Check whether two conference names are genuinely identical.

    A fuzzy score of 100 does NOT imply identity: token_set_ratio returns 100
    whenever one name's tokens are a subset of the other's (e.g. "PyCon Africa"
    vs "PyCon South Africa"). Only names that are equal after case, accent and
    whitespace normalization may be auto-merged without confirmation.

    Parameters
    ----------
    s1 : str
        First conference name to compare
    s2 : str
        Second conference name to compare

    Returns
    -------
    bool
        True if the names are identical after normalization
    """
    return fold_name(s1) == fold_name(s2)


def is_placeholder_value(value) -> bool:
    """Check if a value is a placeholder (TBA, TBD, None, empty).

    Parameters
    ----------
    value : Any
        Value to check for placeholder status

    Returns
    -------
    bool
        True if value is a placeholder, False otherwise
    """
    if pd.isna(value):
        return True
    if not isinstance(value, str):
        return False
    stripped = str(value).strip().upper()
    return stripped in ("TBA", "TBD", "NONE", "N/A", "") or not stripped


def _row_year(row) -> int | None:
    """Return a merge row's edition year as an int, or None."""
    for key in ("year", "year_x", "year_y"):
        value = row.get(key) if key in row.index else None
        if value is None or pd.isna(value):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _row_link(row) -> str:
    """Return a merge row's main link, preferring the YAML side, or ""."""
    for key in ("link", "link_x", "link_y"):
        value = row.get(key) if key in row.index else None
        if isinstance(value, str) and value:
            return value
    return ""


# The text of every query_yes_no prompt below, values included, goes into the id
# of the queue item it becomes (tidy_conf.utils.record_question). Rewording a
# prompt therefore queues every standing question again, once.
def _question_context(row, conference, field, yaml_value, remote_value, source_name) -> dict:
    """Describe a merge question for the desk (see tidy_conf.utils.record_question)."""
    return {
        "conference": conference,
        "year": _row_year(row),
        "field": field,
        "yaml_value": yaml_value,
        "remote_value": remote_value,
        "source_name": source_name,
        "url": _row_link(row),
    }


def is_empty_value(value: Any) -> bool:
    """Check whether a merge value holds nothing.

    None, NaN, a blank string and an empty list or mapping are empty. A list
    is never passed to pd.isnull, which returns an array for it.

    Parameters
    ----------
    value : Any
        Value of one field of a merge row

    Returns
    -------
    bool
        True if the value holds nothing
    """
    if isinstance(value, list | tuple | dict):
        return len(value) == 0
    if isinstance(value, str):
        return not value.strip()
    return value is None or bool(pd.isna(value))


def merge_container_values(
    yaml_value: Any,
    remote_value: Any,
    column: str,
    conference: str,
    logger: logging.Logger,
) -> Any:
    """Merge a field that holds a list or a mapping, such as extra_places or location.

    The YAML value is kept when it holds anything, and the remote value is
    taken only when the YAML value is empty. Different values are logged.

    Parameters
    ----------
    yaml_value : Any
        Value from the YAML source (source of truth)
    remote_value : Any
        Value from the remote source
    column : str
        Field name, for the log
    conference : str
        Conference name, for the log
    logger : logging.Logger
        Logger for the conflict message

    Returns
    -------
    Any
        The value to keep
    """
    if is_empty_value(remote_value):
        return yaml_value
    if is_empty_value(yaml_value):
        return remote_value
    if yaml_value != remote_value:
        logger.info(
            f"Conflict [{conference}][{column}]: YAML={yaml_value!r} vs Remote={remote_value!r} -> keeping YAML",
        )
    return yaml_value


def carry_over_earlier_editions(df_new: pd.DataFrame, path: Path | str, year: int) -> pd.DataFrame:
    """Add the editions before ``year`` that the file at ``path`` holds.

    Both importers rebuild conferences.yml from the editions of ``year`` and
    later. In January, last year's editions are still in conferences.yml,
    since the sort archives an edition only weeks after it ends. Rebuilding
    the file without them would delete them, so they are carried over
    unchanged and the sort archives them on schedule. Only this file is
    read: the importers do not rebuild archive.yml or legacy.yml.

    Parameters
    ----------
    df_new : pd.DataFrame
        Rows the importer is about to write to ``path``
    path : Path | str
        The conferences.yml the importer overwrites
    year : int
        First year of the import

    Returns
    -------
    pd.DataFrame
        ``df_new`` with the earlier editions at the end
    """
    logger = logging.getLogger(__name__)
    try:
        with Path(path).open(encoding="utf-8") as file:
            entries = yaml.safe_load(file) or []
    except FileNotFoundError:
        return df_new
    earlier = pd.DataFrame.from_dict(entries)
    if earlier.empty or "year" not in earlier.columns:
        return df_new
    earlier = earlier[pd.to_numeric(earlier["year"], errors="coerce") < year]
    if earlier.empty:
        return df_new
    logger.info(f"Carrying over {len(earlier)} editions from before {year} in {path}")
    return pd.concat([df_new, earlier], ignore_index=True)


def hold_out_repeated_editions(
    df_yml: pd.DataFrame,
    df_remote: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Keep series with several editions in one year out of the merge.

    A series can run more than one edition in a year under one name, such
    as PyCon China in Shanghai and in Shenzhen. ``fuzzy_match`` and
    ``merge_conferences`` key the editions of a year by name, so two YAML
    rows with one name break them, and a remote row with that name cannot
    be assigned to one of the editions. The YAML editions are returned
    apart, for the caller to write back unchanged, and remote rows with the
    same name are dropped, so they do not come back as one more edition.
    Names are compared ignoring case and surrounding whitespace.

    Parameters
    ----------
    df_yml : pd.DataFrame
        YAML editions of one year
    df_remote : pd.DataFrame
        Remote editions of the same year

    Returns
    -------
    tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]
        (YAML editions to merge, remote editions to merge, YAML editions
        held out)
    """
    logger = logging.getLogger(__name__)
    if "conference" not in df_yml.columns or df_yml.empty:
        return df_yml, df_remote, df_yml.iloc[0:0]

    def name_key(series: pd.Series) -> pd.Series:
        return series.astype(str).str.strip().str.casefold()

    yml_keys = name_key(df_yml["conference"])
    repeated = yml_keys.duplicated(keep=False).to_numpy()
    if not repeated.any():
        return df_yml, df_remote, df_yml.iloc[0:0]

    held = df_yml[repeated]
    held_keys = set(yml_keys[repeated])
    if "conference" in df_remote.columns and not df_remote.empty:
        remote_held = name_key(df_remote["conference"]).isin(held_keys).to_numpy()
        dropped = df_remote[remote_held]
        df_remote = df_remote[~remote_held]
    else:
        dropped = df_remote.iloc[0:0]

    names = sorted(set(held["conference"].astype(str)))
    logger.warning(
        "Not merging %d YAML editions of %s: the series has several editions this "
        "year under one name. Dropped %d remote rows with that name, since they "
        "cannot be assigned to one edition.",
        len(held),
        names,
        len(dropped),
    )
    return df_yml[~repeated], df_remote, held


def apply_alt_names(
    df_yml: pd.DataFrame,
    df_remote: pd.DataFrame,
    known_names: Iterable[str] | None = None,
) -> pd.DataFrame:
    """Give remote rows named by a YAML entry's alt_name that entry's name.

    A remote source may use a series' alternative name ("XtremePython" for the
    entry "Xtreme Python" with that alt_name). Matching on conference names
    alone would then add the edition a second time under the other name.
    An alt_name shared by entries with different names is ambiguous and left
    to the usual matching. A remote name that is itself the name of a series
    in any year ("PyHEP" is a series of its own as well as the alt_name of
    PyHEP.dev) is renamed only when the row starts on the same day as the
    entry with that alt_name, which makes it the same edition.

    Parameters
    ----------
    df_yml : pd.DataFrame
        YAML rows, with "conference" and optionally "alt_name"
    df_remote : pd.DataFrame
        Remote rows, with "conference"
    known_names : Iterable[str], optional
        Series names from every year of the data, when df_yml holds only one

    Returns
    -------
    pd.DataFrame
        A copy of df_remote with the matching names replaced
    """
    if "alt_name" not in df_yml.columns or df_yml.empty or df_remote.empty:
        return df_remote
    _, known_mappings = load_title_mappings(reverse=True)
    extra = [] if known_names is None else list(known_names)
    names = [name for name in [*df_yml["conference"], *extra] if isinstance(name, str)]
    yaml_names = {fold_name(name) for name in names}
    yaml_names |= {fold_name(normalize_conference_name(name, known_mappings)) for name in names}
    by_alt: dict[str, set[str]] = defaultdict(set)
    starts: dict[str, set[str]] = defaultdict(set)
    yaml_starts = df_yml["start"] if "start" in df_yml.columns else [None] * len(df_yml)
    for name, alt, start in zip(df_yml["conference"], df_yml["alt_name"], yaml_starts, strict=False):
        if not (isinstance(name, str) and isinstance(alt, str) and alt.strip()):
            continue
        by_alt[fold_name(alt)].add(name)
        by_alt[fold_name(normalize_conference_name(alt, known_mappings))].add(name)
        if start is not None and not pd.isna(start):
            starts[name].add(str(start)[:10])

    def rename(row):
        remote_name = row["conference"]
        if not isinstance(remote_name, str):
            return remote_name
        key = fold_name(remote_name)
        names = by_alt.get(key, set())
        if len(names) != 1:
            return remote_name
        name = next(iter(names))
        if key in yaml_names:
            start = row.get("start")
            if start is None or pd.isna(start) or str(start)[:10] not in starts[name]:
                return remote_name
        return name

    df_remote = df_remote.copy()
    df_remote["conference"] = df_remote.apply(rename, axis=1)
    return df_remote


def resolve_conflict(
    yaml_val,
    remote_val,
    column: str,
    conference: str,
    logger,
) -> tuple:
    """Resolve a conflict between YAML and remote values.

    Strategy:
    1. If one is a placeholder, use the other
    2. If YAML has a value, prefer it (source of truth)
    3. Log the resolution for debugging

    Parameters
    ----------
    yaml_val : Any
        Value from YAML source (source of truth)
    remote_val : Any
        Value from remote source (CSV/ICS)
    column : str
        Column name where conflict occurs
    conference : str
        Conference name for logging
    logger : logging.Logger
        Logger instance for debug output

    Returns
    -------
    tuple[Any, str]
        (resolved value, resolution reason)
    """
    yaml_is_placeholder = is_placeholder_value(yaml_val)
    remote_is_placeholder = is_placeholder_value(remote_val)

    # If both are placeholders, use YAML (source of truth)
    if yaml_is_placeholder and remote_is_placeholder:
        return yaml_val, "both_placeholder"

    # If YAML is placeholder but remote has value, use remote
    if yaml_is_placeholder and not remote_is_placeholder:
        if MERGE_STRATEGY["log_conflicts"]:
            logger.debug(
                f"Conflict [{conference}][{column}]: Using remote '{remote_val}' (YAML was placeholder)",
            )
        return remote_val, "yaml_placeholder"

    # If remote is placeholder but YAML has value, use YAML
    if not yaml_is_placeholder and remote_is_placeholder:
        return yaml_val, "remote_placeholder"

    # Both have values - prefer YAML as source of truth
    if yaml_val == remote_val:
        return yaml_val, "equal"

    # Values differ - log and use YAML (or prompt user)
    if MERGE_STRATEGY["log_conflicts"]:
        logger.info(
            f"Conflict [{conference}][{column}]: YAML='{yaml_val}' vs Remote='{remote_val}' -> keeping YAML",
        )
    return yaml_val, "yaml_preferred"


def conference_scorer(s1: str, s2: str) -> int:
    """Custom scorer optimized for conference name matching.

    Uses a combination of scoring strategies:
    1. token_sort_ratio: Good for same words in different order
    2. token_set_ratio: Good when one name has extra words
    3. partial_ratio: Good for substring matches

    Parameters
    ----------
    s1 : str
        First conference name to compare
    s2 : str
        Second conference name to compare

    Returns
    -------
    int
        Maximum similarity score from all strategies (0-100)
    """
    # Normalize case, accents, and whitespace for comparison
    s1_lower = fold_name(s1)
    s2_lower = fold_name(s2)

    # Calculate different similarity scores
    scores = [
        fuzz.token_sort_ratio(s1_lower, s2_lower),
        fuzz.token_set_ratio(s1_lower, s2_lower),
        fuzz.ratio(s1_lower, s2_lower),
    ]

    # For short names, also try partial matching
    if len(s1_lower) < 20 or len(s2_lower) < 20:
        scores.append(fuzz.partial_ratio(s1_lower, s2_lower))

    return max(scores)


def fuzzy_match(
    df_yml: pd.DataFrame,
    df_remote: pd.DataFrame,
    report: MergeReport | None = None,
    source_name: str | None = None,
    known_names: Iterable[str] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, MergeReport]:
    """Fuzzy merge conferences from two pandas dataframes on title.

    Loads known mappings from a YAML file and uses them to harmonise conference titles.
    Updates those when we find a Fuzzy match.

    Keeps temporary track of rejections to avoid asking the same question multiple
    times. Also respects explicit exclusions from titles.yml to prevent known
    false-positive matches (e.g., PyCon Austria vs PyCon Australia).

    Parameters
    ----------
    df_yml : pd.DataFrame
        YAML source DataFrame (source of truth)
    df_remote : pd.DataFrame
        Remote source DataFrame (CSV or ICS)
    report : MergeReport, optional
        Merge report for tracking operations
    source_name : str, optional
        Name of the remote source, recorded with questions asked where no
        one can answer them
    known_names : Iterable[str], optional
        Series names from every year of the data, so a remote name that is
        a series of its own is never taken for another series' alt_name

    Returns
    -------
    tuple[pd.DataFrame, pd.DataFrame, MergeReport]
        (merged DataFrame, remote DataFrame, merge report)
    """
    logger = logging.getLogger(__name__)
    logger.info(
        f"Starting fuzzy_match with df_yml shape: {df_yml.shape}, df_remote shape: {df_remote.shape}",
    )

    # Initialize or update merge report
    if report is None:
        report = MergeReport()

    # Validate inputs before proceeding
    inputs_valid, report = validate_merge_inputs(df_yml, df_remote, report)
    if not inputs_valid:
        logger.warning("Input validation failed, attempting to continue with warnings")
        # Don't raise - try to continue and track issues

    # Ensure conference names are strings
    df_yml = ensure_conference_strings(df_yml, "YAML")
    df_remote = ensure_conference_strings(df_remote, "Remote")

    # Tidy conference names
    df_yml = tidy_df_names(df_yml)
    df_remote = tidy_df_names(df_remote)
    df_remote = apply_alt_names(df_yml, df_remote, known_names)

    # Log state after tidying
    log_dataframe_state(df_yml, "df_yml after tidy_df_names")
    log_dataframe_state(df_remote, "df_remote after tidy_df_names")

    logger.debug(
        f"After tidy_df_names - df_yml shape: {df_yml.shape}, df_remote shape: {df_remote.shape}",
    )
    logger.debug(f"df_yml columns: {df_yml.columns.tolist()}")
    logger.debug(f"df_remote columns: {df_remote.columns.tolist()}")

    # Load rejections (pairs that should never match)
    _, known_rejections = load_title_mappings(
        path="utils/tidy_conf/data/rejections.yml",
    )

    # Convert rejections to frozenset pairs for fast lookup
    # Format: {name1: {variations: [name2, name3]}, ...}
    all_exclusions = set()
    for name1, data in known_rejections.items():
        variations = data.get("variations", []) if isinstance(data, dict) else []
        all_exclusions.update(frozenset([name1, name2]) for name2 in variations)

    logger.debug(f"Loaded {len(all_exclusions)} rejection pairs from rejections.yml")

    new_mappings = defaultdict(list)
    new_rejections = defaultdict(list)

    # Set index for remote dataframe
    df_remote = df_remote.set_index("conference", drop=False)
    df_remote.index.rename("title_match", inplace=True)

    df = df_yml.copy()

    # Get closest match for titles using our custom scorer
    df["title_match"] = df["conference"].apply(
        lambda x: process.extract(
            x,
            df_remote["conference"],
            scorer=conference_scorer,
            limit=1,
        ),
    )

    # Helper function to check if a pair is excluded (permanent or session-based)
    def is_excluded(name1, name2):
        """Check if two conference names are in the combined exclusion list."""
        return frozenset([name1, name2]) in all_exclusions

    def best_match(title_match):
        """Extract (title, score) from a process.extract result (2- or 3-tuple)."""
        match_result = title_match[0]
        if len(match_result) == 3:
            title, prob, _ = match_result
        else:
            title, prob = match_result
        return title, prob

    # Remote titles already spoken for by a YAML row with the genuinely
    # identical name. No other YAML row may merge into these - otherwise two
    # distinct conferences collapse into one row and one of them is lost
    # (e.g. "PyCon South Africa" must not merge into remote "PyCon Africa"
    # when a YAML "PyCon Africa" also exists).
    identical_titles = set()
    for _, row in df.iterrows():
        if isinstance(row["title_match"], str) or not row["title_match"]:
            continue
        title, _prob = best_match(row["title_match"])
        if is_identical_name(row["conference"], title):
            identical_titles.add(title)

    # Remote titles claimed by a YAML row during this run (title -> yaml name)
    claimed_titles = {}

    # Process matches and track in report
    for i, row in df.iterrows():
        if isinstance(row["title_match"], str):
            continue
        if not row["title_match"]:
            continue

        title, prob = best_match(row["title_match"])

        conference_name = row["conference"]
        year = row.get("year", 0)

        # Create merge record for tracking
        record = MergeRecord(
            yaml_name=conference_name,
            remote_name=title,
            match_score=prob,
            match_type="pending",
            action="pending",
            year=int(year) if pd.notna(year) else 0,
        )

        # Check if this pair is excluded (either permanent from titles.yml or session-based)
        if is_excluded(conference_name, title):
            logger.info(
                f"Excluded match: '{conference_name}' and '{title}' are in exclusion list",
            )
            df.at[i, "title_match"] = conference_name  # Use original name, not index
            record.match_type = "excluded"
            record.action = "kept_yaml"
        elif prob >= EXACT_MATCH_THRESHOLD and is_identical_name(conference_name, title):
            # Only genuinely identical names merge automatically. A score of
            # 100 alone is NOT sufficient: token_set_ratio scores 100 whenever
            # one name's tokens are a subset of the other's.
            if title in claimed_titles and claimed_titles[title] != conference_name:
                logger.warning(
                    f"Remote '{title}' already claimed by '{claimed_titles[title]}', "
                    f"keeping '{conference_name}' separate",
                )
                df.at[i, "title_match"] = conference_name
                record.match_type = "exact"
                record.action = "kept_yaml"
            else:
                logger.debug(
                    f"Exact match: '{conference_name}' -> '{title}' (score: {prob})",
                )
                if title != conference_name:
                    # Identical after accent/case folding but spelled differently.
                    # YAML is the source of truth, so key the remote row by the YAML
                    # spelling and remember the remote spelling as a variation.
                    df_remote = df_remote.rename(index={title: conference_name})
                    new_mappings[conference_name].append(title)
                df.at[i, "title_match"] = conference_name
                claimed_titles[title] = conference_name
                record.match_type = "exact"
                record.action = "merged"
        elif prob >= FUZZY_MATCH_THRESHOLD:
            if title in identical_titles or title in claimed_titles:
                # Remote row already belongs to its identically-named YAML
                # entry (or was claimed earlier) - never merge another
                # conference into it.
                logger.info(
                    f"Skipping fuzzy match: remote '{title}' already belongs to an "
                    f"identically-named entry, keeping '{conference_name}' separate",
                )
                df.at[i, "title_match"] = conference_name
                record.match_type = "fuzzy"
                record.action = "kept_yaml"
            # Prompt user for fuzzy matches that aren't excluded
            elif not query_yes_no(
                f"Do '{row['conference']}' and '{title}' match? (y/n): ",
                context=_question_context(row, conference_name, "conference", row["conference"], title, source_name),
            ):
                logger.info(
                    f"Fuzzy match rejected: '{conference_name}' vs '{title}' (score: {prob})",
                )
                new_rejections[title].append(conference_name)
                new_rejections[conference_name].append(title)
                df.at[i, "title_match"] = conference_name  # Use original name, not index
                record.match_type = "fuzzy"
                record.action = "kept_yaml"
            else:
                new_mappings[conference_name].append(title)
                df.at[i, "title_match"] = title
                claimed_titles[title] = conference_name
                record.match_type = "fuzzy"
                record.action = "merged"
        else:
            logger.debug(
                f"No match: '{conference_name}' (best: '{title}', score: {prob})",
            )
            df.at[i, "title_match"] = conference_name  # Use original name, not index
            record.match_type = "no_match"
            record.action = "kept_yaml"

        # Add record to report
        report.add_record(record)

    # Update mappings and rejections
    update_title_mappings(new_mappings)
    update_title_mappings(new_rejections, path="utils/tidy_conf/data/rejections.yml")

    # Ensure all title_match values are strings (not lists from process.extract)
    for i, row in df.iterrows():
        if not isinstance(row["title_match"], str):
            # Fall back to original conference name
            original_name = row.get("conference", str(i))
            df.at[i, "title_match"] = original_name if isinstance(original_name, str) else str(i)
            logger.debug(
                f"Converted title_match[{i}] to string: {df.at[i, 'title_match']}",
            )

    # Combine dataframes
    logger.info("Combining dataframes using title_match index")
    df.set_index("title_match", inplace=True)
    logger.debug(f"df index after set_index: {df.index.tolist()[:5]}...")

    df_new = df.combine_first(df_remote)
    logger.info(f"Combined dataframe shape: {df_new.shape}")
    logger.debug(f"df_new index: {df_new.index.tolist()[:5]}...")

    # Validate that the index contains actual conference names, not integers
    integer_indices = [idx for idx in df_new.index if isinstance(idx, int)]
    if integer_indices:
        logger.warning(
            f"Found {len(integer_indices)} integer indices in df_new: {integer_indices[:5]}...",
        )

    # Fill missing CFPs with "TBA"
    df_new.loc[df_new["cfp"].isna(), "cfp"] = "TBA"

    # Update report with final counts
    report.total_output = len(df_new)

    # Check for data loss
    if not report.validate_no_data_loss():
        logger.warning("Potential data loss detected - check merge report for details")

    logger.info("fuzzy_match completed successfully")
    logger.info(
        f"Merge summary: {report.exact_matches} exact, {report.fuzzy_matches} fuzzy, "
        f"{report.excluded_matches} excluded, {report.no_matches} no match",
    )

    return df_new, df_remote, report


def merge_conferences(
    df_yml: pd.DataFrame,
    df_remote: pd.DataFrame,
    report: MergeReport | None = None,
    source_name: str | None = None,
) -> pd.DataFrame:
    """Merge two dataframes on title and interactively resolve conflicts.

    Merge Strategy (defined by MERGE_STRATEGY):
    - YAML is the source of truth for existing conferences
    - Remote data enriches YAML with new or missing information
    - Non-TBA values are preferred over TBA/TBD placeholders
    - Conflicts are logged and can be resolved interactively

    Parameters
    ----------
    df_yml : pd.DataFrame
        YAML source DataFrame (source of truth)
    df_remote : pd.DataFrame
        Remote source DataFrame
    report : MergeReport, optional
        Merge report for tracking operations
    source_name : str, optional
        Name of the remote source, recorded with questions asked where no
        one can answer them

    Returns
    -------
    pd.DataFrame
        Merged DataFrame
    """
    logger = logging.getLogger(__name__)
    logger.info(
        f"Starting merge_conferences with df_yml shape: {df_yml.shape}, df_remote shape: {df_remote.shape}",
    )

    # Initialize report if not provided
    if report is None:
        report = MergeReport()
        report.source_yaml_count = len(df_yml)
        report.source_remote_count = len(df_remote)

    # Data validation before merge
    logger.debug(f"df_yml columns: {df_yml.columns.tolist()}")
    logger.debug(f"df_remote columns: {df_remote.columns.tolist()}")
    logger.debug(
        f"df_yml index: {df_yml.index.tolist()[:5]}...",
    )  # Show first 5 indices
    logger.debug(f"df_remote index: {df_remote.index.tolist()[:5]}...")

    df_new = get_schema()
    columns = df_new.columns.tolist()
    logger.debug(f"Schema columns: {columns}")

    with contextlib.suppress(KeyError):
        logger.debug("Dropping 'conference' column from df_yml")
        df_yml = df_yml.drop(["conference"], axis=1)
    with contextlib.suppress(KeyError):
        logger.debug("Dropping 'conference' column from df_remote")
        df_remote = df_remote.drop(["conference"], axis=1)

    logger.info("Performing pandas merge on 'title_match'")
    df_merge = pd.merge(
        left=df_yml,
        right=df_remote,
        how="outer",
        on="title_match",
        validate="one_to_one",
    )
    logger.info(f"Merge completed. df_merge shape: {df_merge.shape}")
    logger.debug(f"df_merge columns: {df_merge.columns.tolist()}")
    logger.debug(f"df_merge index: {df_merge.index.tolist()[:5]}...")

    for i, row in df_merge.iterrows():
        # Use the actual conference name from title_match index, not the row index
        conference_name = df_merge.index.name if hasattr(df_merge.index, "name") and df_merge.index.name else i
        if hasattr(row, "name") and row.name:
            conference_name = row.name
            logger.debug(f"Using row.name for conference: {conference_name}")
        elif "title_match" in row and pd.notna(row["title_match"]):
            conference_name = row["title_match"]
            logger.debug(f"Using title_match for conference: {conference_name}")
        else:
            logger.warning(f"Falling back to index {i} for conference name")
            conference_name = i

        # Validate conference name is a string
        if not isinstance(conference_name, str):
            logger.error(
                f"Conference name is not a string: {type(conference_name)} = {conference_name}",
            )
            conference_name = str(conference_name)

        df_new.loc[i, "conference"] = conference_name
        logger.debug(f"Set conference[{i}] = {conference_name}")
        for column in columns:
            cx, cy = column + "_x", column + "_y"
            # print(i,cx,cy,cx in df_merge.columns and cy in df_merge.columns,column in df_merge.columns,)
            if cx in df_merge.columns and cy in df_merge.columns:
                rx, ry = row[cx], row[cy]
                # Lists and mappings (extra_places, location) cannot go through
                # the checks below: pd.isnull returns an array for a list.
                if isinstance(rx, list | tuple | dict) or isinstance(ry, list | tuple | dict):
                    df_new.at[i, column] = merge_container_values(rx, ry, column, conference_name, logger)
                    continue
                # Country names are normalised in the place field only.
                # Replacing them inside other fields changes links ("GB" in a
                # form id) and names ("PyCon Korea" grows a "South" each run).
                if column == "place":
                    if isinstance(rx, str):
                        rx = normalize_place(rx)
                    if isinstance(ry, str):
                        ry = normalize_place(ry)
                # Prefer my sponsor info if exists
                if column == "sponsor" and not pd.isnull(rx):
                    ry = rx
                # Some text processing
                if isinstance(rx, str) and isinstance(ry, str):
                    # Remove whitespaces
                    rx, ry = str.strip(rx), str.strip(ry)
                    # Look at strings with extra information
                    if rx.split(" ")[0] == ry.split(" ")[0] and rx.split(" ")[-1] == ry.split(" ")[-1]:
                        if len(ry) > len(rx):
                            df_new.loc[i, column] = rx
                            ry = rx
                        else:
                            df_new.loc[i, column] = ry
                            rx = ry
                    # Partial strings such as CFP
                    if rx.startswith(ry):
                        ry = rx
                    elif ry.startswith(rx):
                        rx = ry
                    if rx.endswith(ry):
                        rx = ry
                    elif ry.endswith(rx):
                        ry = rx
                if rx == ry:
                    # When both are equal just assign
                    df_new.loc[i, column] = rx
                elif pd.isnull(rx) and ry:
                    # If one is empty use the other
                    df_new.loc[i, column] = ry
                elif rx and pd.isnull(ry):
                    # If one is empty use the other
                    df_new.loc[i, column] = rx
                elif type(rx) is not type(ry):
                    # Use non-string on different types
                    if str(rx).strip() == str(ry).strip():
                        if isinstance(rx, str):
                            df_new.loc[i, column] = ry
                            rx = ry
                        elif isinstance(ry, str):
                            df_new.loc[i, column] = rx
                            ry = rx
                    else:
                        if query_yes_no(
                            f"For {i} in column '{column}' would you prefer '{ry}' or keep '{rx}'?",
                            context=_question_context(row, conference_name, column, rx, ry, source_name),
                        ):
                            df_new.loc[i, column] = ry
                        else:
                            df_new.loc[i, column] = rx
                elif column == "cfp_ext":
                    # Skip cfp_ext
                    continue
                elif column == "cfp" and rx != ry:
                    if "TBA" in rx:
                        df_new.loc[i, column] = ry
                    elif "TBA" in ry:
                        df_new.loc[i, column] = rx
                    else:
                        # Extract a time signature from the cfp
                        cfp_time_x = cfp_time_y = ""
                        if " " in rx and " " not in ry:
                            cfp_time_y = " " + rx.split(" ")[1]
                        elif " " not in rx and " " in ry:
                            cfp_time_x = " " + ry.split(" ")[1]

                        # Check if the cfp_ext columns exist before accessing them
                        # These columns may not exist if one dataframe doesn't have cfp_ext
                        cfp_ext_x = row.get("cfp_ext_x") if "cfp_ext_x" in row.index else None
                        cfp_ext_y = row.get("cfp_ext_y") if "cfp_ext_y" in row.index else None

                        # Check if the cfp_ext is the same and if so update the cfp
                        if cfp_ext_x is not None and rx + cfp_time_x == cfp_ext_x:
                            df_new.loc[i, "cfp"] = ry + cfp_time_y
                            df_new.loc[i, "cfp_ext"] = rx + cfp_time_x
                            continue
                        if cfp_ext_y is not None and ry + cfp_time_y == cfp_ext_y:
                            df_new.loc[i, "cfp"] = rx + cfp_time_x
                            df_new.loc[i, "cfp_ext"] = ry + cfp_time_y
                            continue
                        if cfp_ext_y is not None and rx + cfp_time_x == cfp_ext_y:
                            df_new.loc[i, "cfp"] = ry + cfp_time_y
                            df_new.loc[i, "cfp_ext"] = rx + cfp_time_x
                            continue
                        if cfp_ext_x is not None and ry + cfp_time_y == cfp_ext_x:
                            df_new.loc[i, "cfp"] = rx + cfp_time_x
                            df_new.loc[i, "cfp_ext"] = ry + cfp_time_y
                            continue
                        # Give a choice
                        if query_yes_no(
                            (
                                f"For {i} in column '{column}' would you prefer "
                                f"'{ry + cfp_time_y}' or keep '{rx + cfp_time_x}'?"
                            ),
                            context=_question_context(
                                row,
                                conference_name,
                                column,
                                rx + cfp_time_x,
                                ry + cfp_time_y,
                                source_name,
                            ),
                        ):
                            df_new.loc[i, column] = ry + cfp_time_y
                        else:
                            # Check if it's an extension of the deadline and update both
                            # No context: the cfp question above already queued
                            # both deadlines for the desk.
                            if query_yes_no("Is this an extension?"):
                                rrx, rry = (
                                    int(rx.replace("-", "").split(" ")[0]),
                                    int(
                                        ry.replace("-", "").split(" ")[0],
                                    ),
                                )
                                if rrx < rry:
                                    df_new.loc[i, "cfp"] = rx + cfp_time_x
                                    df_new.loc[i, "cfp_ext"] = ry + cfp_time_y
                                else:
                                    df_new.loc[i, "cfp"] = ry + cfp_time_y
                                    df_new.loc[i, "cfp_ext"] = rx + cfp_time_x
                            else:
                                df_new.loc[i, column] = rx + cfp_time_x
                elif column == "place" and rx != ry:
                    # Special Place stuff
                    rxx = ", ".join((rx.split(",")[0].strip(), rx.split(",")[-1].strip())) if "," in rx else rx
                    ryy = ", ".join((ry.split(",")[0].strip(), ry.split(",")[-1].strip())) if "," in ry else ry

                    # Chill on the TBA
                    if rxx == ryy or rxx in ["TBD", "TBA", "None"]:
                        df_new.loc[i, column] = ryy
                    elif ryy in ["TBD", "TBA", "None"]:
                        df_new.loc[i, column] = rxx
                    elif rx in ry:
                        # If one is a substring of the other use the longer one
                        df_new.loc[i, column] = ry
                    elif ry in rx:
                        df_new.loc[i, column] = rx
                    elif rxx in ryy:
                        df_new.loc[i, column] = ryy
                    elif ryy in rxx:
                        df_new.loc[i, column] = rxx
                    else:
                        if query_yes_no(
                            f"For {i} in column '{column}' would you prefer '{ryy}' or keep '{rxx}'?",
                            context=_question_context(row, conference_name, column, rxx, ryy, source_name),
                        ):
                            df_new.loc[i, column] = ryy
                        else:
                            df_new.loc[i, column] = rxx
                else:
                    # For everything else give a choice
                    if query_yes_no(
                        f"For {i} in column '{column}' would you prefer '{ry}' or keep '{rx}'?",
                        context=_question_context(row, conference_name, column, rx, ry, source_name),
                    ):
                        df_new.loc[i, column] = ry
                    else:
                        df_new.loc[i, column] = rx
            elif column in df_merge.columns:
                # Sorry for this code, it's the new Pandas "non-empty merge" stuff...
                df_new[column] = (
                    df_new[column].copy()
                    if df_merge[column].empty
                    else (
                        df_merge[column].copy()
                        if df_new[column].empty
                        else df_new[column].combine_first(df_merge[column])
                    )
                )

    # Fill in missing CFPs with TBA
    df_new.loc[df_new.cfp.isna(), "cfp"] = "TBA"

    # Final validation before returning
    logger.info(f"Merge completed. Final df_new shape: {df_new.shape}")
    logger.debug(f"Final df_new columns: {df_new.columns.tolist()}")

    # Validate conference names
    invalid_conferences = df_new[
        ~df_new["conference"].apply(
            lambda x: isinstance(x, str) and len(str(x).strip()) > 0,
        )
    ]
    if not invalid_conferences.empty:
        logger.error(
            f"Found {len(invalid_conferences)} rows with invalid conference names:",
        )
        for idx, row in invalid_conferences.iterrows():
            logger.error(
                f"  Row {idx}: conference = {row['conference']} (type: {type(row['conference'])})",
            )

    # Check for null conference names
    null_conferences = df_new[df_new["conference"].isna()]
    if not null_conferences.empty:
        logger.error(f"Found {len(null_conferences)} rows with null conference names")

    logger.info("Merge validation completed")
    return df_new
