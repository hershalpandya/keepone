"""Starter ``rules.toml`` mining for ``keepone tags suggest``.

Inspects parent folder names across present catalog copies and historical Known
Paths, filters out generic/low-signal names and folders already covered by
existing ``rules.toml`` rules, guesses a likely facet (``school``, ``job``,
``event``, or ``topic``), and renders commented-out valid TOML rules annotated
with file counts.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .catalog import Catalog, normalize_known_path
from .tags import _build_content_index, known_paths_by_key
from .tags_rules import default_rules_path, load_rules, matches_segment, tokenize

_UNSAFE_TOML_CHARS = re.compile("[\x7f-\x9f\u200e\u200f\u2028-\u202e\u2066-\u2069]")

FACET_ORDER: tuple[str, ...] = ("school", "job", "event", "topic")

_GENERIC_EXACT: frozenset[str] = frozenset(
    {
        "dcim",
        "camera roll",
        "camera uploads",
        "camera",
        "desktop",
        "downloads",
        "documents",
        "my documents",
        "pictures",
        "my pictures",
        "photos",
        "videos",
        "my videos",
        "movies",
        "music",
        "my music",
        "backup",
        "backups",
        "bak",
        "archive",
        "archives",
        "misc",
        "other",
        "temp",
        "tmp",
        "shared",
        "public",
        "inbox",
        "media",
        "files",
        "data",
        "export",
        "exports",
        "import",
        "imports",
        "screenshots",
        "screen shots",
        "saved pictures",
        "attachments",
        "mail attachments",
        "icloud photos",
        "google photos",
        "onedrive",
        "dropbox",
        "keepone quarantine",
        "quarantine",
        "time machine",
        "timemachine",
        "snapshots",
        "snapshot",
        "restore",
        "old",
        "whatsapp images",
        "whatsapp video",
        "whatsapp videos",
    }
)

_NUMBERED_GENERIC_RE = re.compile(r"^(?:new folder|untitled folder|untitled)(?:\s+\d+)?$")
_CAMERA_DIR_RE = re.compile(r"^\d{3}[a-z0-9_]{5}$|^\d{3}[a-z]{3,}$", re.IGNORECASE)
_BARE_YEAR_RE = re.compile(r"^\d{4}$")
_BARE_YEAR_MONTH_RE = re.compile(r"^\d{4}[-_.]?(?:0[1-9]|1[0-2])$")
_BARE_DATE_RE = re.compile(r"^\d{4}[-_.]?(?:0[1-9]|1[0-2])[-_.]?(?:0[1-9]|[12]\d|3[01])$")
_BARE_NUMERIC_RE = re.compile(r"^\d+(?:[-_.\s]+\d+)*$")

_MONTH_NAMES: frozenset[str] = frozenset(
    {
        "january", "february", "march", "april", "may", "june",
        "july", "august", "september", "october", "november", "december",
        "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
    }
)

_SCHOOL_TOKENS: frozenset[str] = frozenset(
    {
        "school", "university", "univ", "college", "academy", "institute",
        "campus", "class", "classes", "course", "courses", "lecture", "lectures",
        "homework", "hw", "assignment", "assignments", "thesis", "dissertation",
        "semester", "quarter", "undergrad", "grad", "graduate", "mba", "phd",
        "alumni", "syllabus", "exam", "exams", "midterm", "final",
        "ucla", "mit", "stanford", "berkeley", "harvard", "yale", "princeton",
        "columbia", "cornell", "nyu", "cmu", "caltech", "oxford", "cambridge",
    }
)

_JOB_TOKENS: frozenset[str] = frozenset(
    {
        "job", "jobs", "work", "career", "resume", "resumes", "cv",
        "interview", "interviews", "payroll", "salary", "offer", "onboarding",
        "company", "corp", "inc", "llc", "office", "client", "clients",
        "consulting", "freelance", "employer", "hr", "benefits", "paystub",
        "paystubs", "internship", "intern", "w2", "1099", "invoice", "invoices",
    }
)

_EVENT_TOKENS: frozenset[str] = frozenset(
    {
        "wedding", "birthday", "bday", "graduation", "trip", "trips",
        "vacation", "vacations", "holiday", "holidays", "christmas", "xmas",
        "thanksgiving", "halloween", "easter", "reunion", "party", "concert",
        "festival", "conference", "summit", "hackathon", "retreat",
        "anniversary", "honeymoon", "tour", "ceremony", "gala", "celebration",
        "cruise", "safari", "roadtrip",
    }
)


@dataclass(frozen=True)
class FolderSuggestion:
    """A single mined folder suggestion grouped under a guessed facet."""

    facet: str
    name: str
    pattern: str
    file_count: int


@dataclass(frozen=True)
class SuggestResult:
    """Collection of starter rule suggestions ordered by facet and count."""

    suggestions: tuple[FolderSuggestion, ...]
    min_files: int
    rules_path: Path | None = None

    def by_facet(self) -> dict[str, tuple[FolderSuggestion, ...]]:
        grouped: dict[str, list[FolderSuggestion]] = defaultdict(list)
        for s in self.suggestions:
            grouped[s.facet].append(s)
        return {facet: tuple(grouped[facet]) for facet in FACET_ORDER if facet in grouped}


def _is_low_signal_folder(name: str) -> bool:
    stripped = name.strip()
    if len(stripped) < 2:
        return True
    tokens = tokenize(stripped)
    if not tokens:
        return True

    joined = " ".join(tokens)
    if joined in _GENERIC_EXACT or _NUMBERED_GENERIC_RE.match(joined):
        return True
    if _CAMERA_DIR_RE.match(stripped):
        return True
    if (
        _BARE_YEAR_RE.match(stripped)
        or _BARE_YEAR_MONTH_RE.match(stripped)
        or _BARE_DATE_RE.match(stripped)
        or _BARE_NUMERIC_RE.match(stripped)
    ):
        return True
    return len(tokens) == 1 and tokens[0] in _MONTH_NAMES


def guess_facet(folder_name: str) -> str:
    """Guess a starter tag facet (``school``, ``job``, ``event``, or ``topic``)."""
    tokens = set(tokenize(folder_name))
    if tokens & _SCHOOL_TOKENS:
        return "school"
    if tokens & _JOB_TOKENS:
        return "job"
    if tokens & _EVENT_TOKENS:
        return "event"
    return "topic"


def suggest_rules(
    catalog: Catalog,
    *,
    min_files: int = 5,
    rules_path: Path | str | None = None,
) -> SuggestResult:
    """Mine parent folder names across present copies and Known Paths to suggest starter rules."""
    if min_files < 1:
        raise ValueError(f"min_files must be >= 1, got {min_files}")

    if rules_path is not None:
        existing_rules = load_rules(rules_path, required=True)
    else:
        existing_rules = load_rules(default_rules_path(catalog.path), required=False)

    counts: Counter[str] = Counter()
    casings: dict[str, Counter[str]] = defaultdict(Counter)
    seen_paths: set[tuple[str | None, str, str]] = set()
    stores_by_id = {s.id: s.name for s in catalog.stores()}
    idx = _build_content_index(catalog)

    def _mine_path(norm_rel: str) -> None:
        parts = PurePosixPath(norm_rel).parent.parts
        seen_in_path: set[str] = set()
        for raw_seg in parts:
            if raw_seg in ("", ".", "/"):
                continue
            seg = raw_seg.strip()
            if not seg:
                continue
            norm = seg.casefold()
            if norm in seen_in_path:
                continue
            seen_in_path.add(norm)
            counts[norm] += 1
            casings[norm][seg] += 1

    for row in catalog.files(present_only=True):
        norm_rel = normalize_known_path(row["rel_path"])
        if norm_rel is None:
            continue
        store_name = stores_by_id[row["store_id"]]
        canonical = idx.path_to_canonical.get((row["store_id"], row["rel_path"]))
        dedup_key: tuple[str | None, str, str] = (canonical, store_name, norm_rel)
        if dedup_key in seen_paths:
            continue
        seen_paths.add(dedup_key)
        _mine_path(norm_rel)

    for content_key, known_list in known_paths_by_key(catalog, _index=idx).items():
        if content_key in idx.conflict_keys:
            continue
        for kp in known_list:
            norm_rel = normalize_known_path(kp.rel_path)
            if norm_rel is None:
                continue
            dedup_key = (content_key, kp.store_name, norm_rel)
            if dedup_key in seen_paths:
                continue
            seen_paths.add(dedup_key)
            _mine_path(norm_rel)

    grouped: dict[str, list[FolderSuggestion]] = defaultdict(list)
    for norm, count in counts.items():
        if count < min_files:
            continue
        display_name = min(casings[norm].items(), key=lambda item: (-item[1], item[0]))[0]
        if _is_low_signal_folder(display_name):
            continue
        if matches_segment(display_name, existing_rules):
            continue
        tokens = tokenize(display_name)
        pattern = " ".join(tokens)
        facet = guess_facet(display_name)
        grouped[facet].append(
            FolderSuggestion(
                facet=facet,
                name=display_name,
                pattern=pattern,
                file_count=count,
            )
        )

    ordered: list[FolderSuggestion] = []
    for facet in FACET_ORDER:
        items = grouped.get(facet)
        if not items:
            continue
        items.sort(key=lambda s: (-s.file_count, s.name.casefold(), s.name))
        ordered.extend(items)

    return SuggestResult(
        suggestions=tuple(ordered),
        min_files=min_files,
        rules_path=existing_rules.source_path,
    )


def render_suggested_rules(result: SuggestResult) -> str:
    """Render ``result`` as commented-out, valid TOML annotated with file counts."""
    lines = ["# Suggested KeepOne tag rules (uncomment and edit as needed)"]
    grouped = result.by_facet()
    if not grouped:
        lines.append("# No new folder suggestions found.")
        return "\n".join(lines) + "\n"

    for facet, items in grouped.items():
        lines.append("")
        lines.append(f"# [tags.{facet}]")
        for item in items:
            key = _escape_toml_string(item.name)
            pat = _escape_toml_string(item.pattern)
            noun = "file" if item.file_count == 1 else "files"
            lines.append(f"# {key} = [{pat}]  # {item.file_count} {noun}")

    return "\n".join(lines) + "\n"


def _escape_toml_string(value: str) -> str:
    encoded = json.dumps(value, ensure_ascii=False)
    return _UNSAFE_TOML_CHARS.sub(lambda m: f"\\u{ord(m[0]):04x}", encoded)


def write_suggested_rules(
    result: SuggestResult,
    out_path: Path | str,
    *,
    force: bool = False,
) -> Path:
    """Write rendered starter rules to ``out_path``, guarding against overwrites."""
    p = Path(out_path)
    if p.exists() and not force:
        raise FileExistsError(f"output file already exists: {p} (use --force to overwrite)")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_suggested_rules(result), encoding="utf-8")
    return p
