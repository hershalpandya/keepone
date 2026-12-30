"""Turn coordinates into a place name with reverse_geocoder, if it is installed.

The package and its city data are local; nothing is sent over the network.
"""

from __future__ import annotations

import importlib
import importlib.util
from collections.abc import Sequence
from pathlib import Path

from .metadata_exiftool import clean_text

# Bump when a change here should make `keepone metadata` look places up again.
GEO_VERSION = 1

_PACKAGE = "reverse_geocoder"
# Without this file beside the package, the library downloads it from the internet.
_DATA_FILE = "rg_cities1000.csv"


class GeocoderError(RuntimeError):
    """The geocoding library failed."""


def geocoder_problem() -> str | None:
    """Why geocoding cannot run, or None. Does not import the package."""
    try:
        spec = importlib.util.find_spec(_PACKAGE)
    except (ImportError, ValueError):
        spec = None
    if spec is None or spec.origin is None:
        return "not installed"
    if not (Path(spec.origin).parent / _DATA_FILE).is_file():
        return "its city data file is missing"
    return None


def _place(found: object) -> str | None:
    assert isinstance(found, dict)
    name, country = clean_text(found.get("name")), clean_text(found.get("cc"))
    return clean_text(f"{name}, {country}") if name and country else None


def locate(coords: Sequence[tuple[float, float]]) -> list[str | None]:
    """Name the nearest city of each (latitude, longitude) as "City, CC".

    Call only when :func:`geocoder_problem` returns None.
    """
    try:
        library = importlib.import_module(_PACKAGE)
        # mode=1 stays in this process; mode=2 starts more.
        found = library.RGeocoder(mode=1, verbose=False).query(list(coords))
        return [_place(entry) for _, entry in zip(coords, found, strict=True)]
    except Exception as exc:  # third-party code: any failure means no place names
        raise GeocoderError(f"{_PACKAGE} failed: {type(exc).__name__}: {exc}") from exc
