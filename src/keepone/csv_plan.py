"""Reading and writing the reviewable CSV plans.

Plans are opened in spreadsheets, and file names come from other people's drives:
a name such as ``=HYPERLINK(...)`` would run as a formula. Such cells get a leading
apostrophe on write, removed again on read, so paths round-trip exactly.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

_NEEDS_GUARD = re.compile(r"'*[=+\-@\t\r]")
_GUARDED = re.compile(r"'+[=+\-@\t\r]")


def _guard(value: object) -> object:
    return f"'{value}" if isinstance(value, str) and _NEEDS_GUARD.match(value) else value


def write_rows(
    out: str | Path, fields: Sequence[str], rows: Iterable[Mapping[str, object]]
) -> None:
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _guard(v) for k, v in row.items()})


def read_rows(path: str | Path, fields: Sequence[str], *, what: str) -> list[dict[str, str]]:
    """Rows of a plan; accepts the byte-order mark that Excel adds."""
    with Path(path).open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        header = reader.fieldnames
        rows = [
            {k: v[1:] if isinstance(v, str) and _GUARDED.match(v) else v for k, v in row.items()}
            for row in reader
        ]
    if header is not None:
        missing = set(fields) - set(header)
        if missing:
            raise ValueError(f"{what} file is missing columns: {sorted(missing)}")
    return rows
