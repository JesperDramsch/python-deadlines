"""Read the maintainer's decisions register, data/decisions.yml.

The register keeps the maintainer's answers about series and editions so the
desk does not ask them again: which series are out of scope or retired, which
are settled as in scope, and answers to single questions. The file's header
explains each field. ``load_decisions`` reads and checks it, and raises
``ValueError`` naming every problem, so the sort fails loudly on a bad edit.
"""

import unicodedata
from datetime import date
from pathlib import Path

import yaml

DECISIONS_PATH = Path(__file__).parent / "data" / "decisions.yml"
KINDS = ("out-of-scope", "retired", "in-scope", "answer")
REQUIRED = ("kind", "date", "source", "note")
OPTIONAL = ("year", "field", "revisit")


def sort_key(name: str) -> str:
    """Return the key the register's series names are ordered by: no accents, case-folded."""
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().casefold()


def _as_date(value: object) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _check(series: str, index: int, decision: object) -> list[str]:
    where = f"{series} #{index + 1}"
    if not isinstance(decision, dict):
        return [f"{where}: not a mapping"]
    problems = [f"{where}: missing {field}" for field in REQUIRED if field not in decision]
    unknown = sorted(set(decision) - set(REQUIRED) - set(OPTIONAL))
    if unknown:
        problems.append(f"{where}: unknown fields {', '.join(unknown)}")
    if "kind" in decision and decision["kind"] not in KINDS:
        problems.append(f"{where}: kind {decision['kind']!r} is not one of {', '.join(KINDS)}")
    problems.extend(
        f"{where}: {field} is not a YYYY-MM-DD date"
        for field in ("date", "revisit")
        if field in decision and _as_date(decision[field]) is None
    )
    if "year" in decision and not isinstance(decision["year"], int):
        problems.append(f"{where}: year is not a number")
    problems.extend(
        f"{where}: {field} is empty"
        for field in ("source", "note", "field")
        if field in decision and (not isinstance(decision[field], str) or not decision[field].strip())
    )
    return problems


def load_decisions(path: Path = DECISIONS_PATH) -> dict[str, list[dict]]:
    """Read and check the register.

    Parameters
    ----------
    path : Path
        The register file. A missing file is an empty register.

    Returns
    -------
    dict[str, list[dict]]
        Series name to its decisions, in file order, with ``date`` and ``revisit`` as dates.

    Raises
    ------
    ValueError
        When the file is not valid YAML or breaks the register's rules; the message names
        every problem.
    """
    path = Path(path)
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as error:
        msg = f"{path}: not valid YAML: {error}"
        raise ValueError(msg) from error
    if not isinstance(data, dict):
        msg = f"{path}: expected a mapping of series names to lists of decisions"
        raise ValueError(msg)

    problems = []
    names = [str(name) for name in data]
    if names != sorted(names, key=sort_key):
        problems.append("series keys are not in sorted order (accents ignored, case-folded)")
    register: dict[str, list[dict]] = {}
    for name, decisions in data.items():
        if not isinstance(decisions, list) or not decisions:
            problems.append(f"{name}: expected a non-empty list of decisions")
            continue
        for index, decision in enumerate(decisions):
            problems.extend(_check(str(name), index, decision))
        register[str(name)] = [
            {**d, **{f: _as_date(d[f]) for f in ("date", "revisit") if f in d}}
            for d in decisions
            if isinstance(d, dict)
        ]
    if problems:
        msg = f"{path}:\n  " + "\n  ".join(problems)
        raise ValueError(msg)
    return register


def active(decision: dict, today: date) -> bool:
    """Return whether a decision applies on ``today``: it has no ``revisit``, or that day is still ahead."""
    revisit = decision.get("revisit")
    return revisit is None or today < revisit
