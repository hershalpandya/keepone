"""Loading, validation, and word/segment-boundary matching for ``rules.toml``.

Shared by ``keepone tags auto`` (rule-based tagging) and ``keepone tags suggest``
(checking whether folder names are already covered by existing rules).

Tag rules live under ``[tags.<facet>]`` tables (see ADR-0004). Unknown top-level
organiser sections such as ``[layout]`` and ``[[override]]`` are ignored.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

_TOKEN_RE = re.compile(r"[^\W_]+")


def tokenize(text: str) -> tuple[str, ...]:
    """Split ``text`` into casefolded alphanumeric tokens at word/segment boundaries."""
    return tuple(_TOKEN_RE.findall(text.casefold()))


def _contains_token_sequence(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    n = len(needle)
    if n == 0 or n > len(haystack):
        return False
    limit = len(haystack) - n + 1
    return any(haystack[i : i + n] == needle for i in range(limit))


def _compile_pattern(raw_pattern: str) -> tuple[tuple[str, ...], ...]:
    segments = [part.strip() for part in raw_pattern.split("/") if part.strip()]
    if not segments:
        raise ValueError(f"invalid empty pattern {raw_pattern!r}")
    compiled: list[tuple[str, ...]] = []
    for seg in segments:
        tokens = tokenize(seg)
        if not tokens:
            raise ValueError(
                f"invalid pattern {raw_pattern!r}: must contain at least one letter or digit"
            )
        compiled.append(tokens)
    return tuple(compiled)


def _match_compiled_pattern(
    compiled: tuple[tuple[str, ...], ...], path_tokens: Sequence[tuple[str, ...]]
) -> bool:
    m = len(compiled)
    if m == 0 or m > len(path_tokens):
        return False
    if m == 1:
        needle = compiled[0]
        return any(_contains_token_sequence(seg_tokens, needle) for seg_tokens in path_tokens)
    limit = len(path_tokens) - m + 1
    for i in range(limit):
        if all(_contains_token_sequence(path_tokens[i + j], compiled[j]) for j in range(m)):
            return True
    return False


def _path_segments_tokens(rel_path: str) -> tuple[tuple[str, ...], ...]:
    parts = PurePosixPath(rel_path.replace("\\", "/")).parts
    return tuple(tokenize(part) for part in parts if part not in ("", ".", "/"))


@dataclass(frozen=True)
class TagRule:
    """A single ``facet:value`` rule with one or more compiled match patterns."""

    facet: str
    value: str
    value_norm: str
    patterns: tuple[str, ...]
    _compiled: tuple[tuple[tuple[str, ...], ...], ...]

    def matches_segment_tokens(self, path_tokens: Sequence[tuple[str, ...]]) -> bool:
        return any(_match_compiled_pattern(c, path_tokens) for c in self._compiled)


@dataclass(frozen=True)
class TagRuleSet:
    """Validated collection of ``[tags.<facet>]`` rules loaded from ``rules.toml``."""

    rules: tuple[TagRule, ...] = ()
    source_path: Path | None = None

    def __bool__(self) -> bool:
        return bool(self.rules)

    def matches_text(self, text: str) -> bool:
        """Return ``True`` if any rule matches a single folder or filename text."""
        tokens = tokenize(text)
        if not tokens:
            return False
        seg_tokens = (tokens,)
        return any(rule.matches_segment_tokens(seg_tokens) for rule in self.rules)

    def match_paths(self, paths: Sequence[str]) -> list[tuple[str, str, str]]:
        """Return deduplicated ``(facet, value, value_norm)`` tags matching any path."""
        if not self.rules or not paths:
            return []
        tokenized_paths = [_path_segments_tokens(p) for p in paths]
        matched: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str]] = set()
        for rule in self.rules:
            key = (rule.facet, rule.value_norm)
            if key in seen:
                continue
            if any(rule.matches_segment_tokens(tp) for tp in tokenized_paths):
                seen.add(key)
                matched.append((rule.facet, rule.value, rule.value_norm))
        return matched


def matches_segment(segment: str, rules: TagRuleSet) -> bool:
    """Return ``True`` if a folder or file segment is already matched by ``rules``."""
    return rules.matches_text(segment)


def default_rules_path(catalog_path: Path | str) -> Path:
    """Return the default ``rules.toml`` path adjacent to ``catalog_path``."""
    return Path(catalog_path).parent / "rules.toml"


def _validate_patterns(raw_patterns: object, label: str) -> tuple[tuple[str, ...], tuple[tuple[tuple[str, ...], ...], ...]]:
    if isinstance(raw_patterns, str):
        items = [raw_patterns]
    elif isinstance(raw_patterns, list):
        if not raw_patterns:
            raise ValueError(f"invalid tag rule {label}: pattern list cannot be empty")
        if not all(isinstance(p, str) for p in raw_patterns):
            raise ValueError(f"invalid tag rule {label}: all patterns must be strings")
        items = raw_patterns
    else:
        raise ValueError(
            f"invalid tag rule {label}: expected a string or list of strings"
        )

    patterns: list[str] = []
    compiled: list[tuple[tuple[str, ...], ...]] = []
    for raw in items:
        pat = raw.strip()
        if not pat:
            raise ValueError(f"invalid tag rule {label}: pattern cannot be empty")
        comp = _compile_pattern(pat)
        patterns.append(pat)
        compiled.append(comp)
    return tuple(patterns), tuple(compiled)


def parse_rules_toml(text: str, *, source_path: Path | None = None) -> TagRuleSet:
    """Parse and validate ``[tags.<facet>]`` sections from TOML text.

    Unknown top-level organiser sections (such as ``[layout]`` and
    ``[[override]]``) are ignored per ADR-0004.
    """
    from .tags import parse_tag

    where = f" in {source_path}" if source_path is not None else ""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid TOML{where}: {exc}") from exc

    raw_tags = data.get("tags")
    if raw_tags is None:
        return TagRuleSet(rules=(), source_path=source_path)
    if not isinstance(raw_tags, dict):
        raise ValueError(f"invalid [tags] section{where}: expected a table")

    rules: list[TagRule] = []
    seen_facets: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()

    for facet_raw, table in raw_tags.items():
        if not isinstance(table, dict):
            raise ValueError(
                f"invalid [tags.{facet_raw}] section{where}: expected a table"
            )
        # Validate facet consistently with parse_tag.
        facet, _dummy_val, _dummy_norm = parse_tag(f"{facet_raw}:_")
        if facet in seen_facets:
            raise ValueError(f"duplicate facet table [tags.{facet}]{where}")
        seen_facets.add(facet)

        for value_raw, raw_patterns in table.items():
            _, value, value_norm = parse_tag(f"{facet}:{value_raw}")
            key = (facet, value_norm)
            if key in seen_keys:
                raise ValueError(f"duplicate tag rule {facet}:{value!r}{where}")
            seen_keys.add(key)

            label = f"{facet}:{value!r}{where}"
            patterns, compiled = _validate_patterns(raw_patterns, label)
            rules.append(
                TagRule(
                    facet=facet,
                    value=value,
                    value_norm=value_norm,
                    patterns=patterns,
                    _compiled=compiled,
                )
            )

    return TagRuleSet(rules=tuple(rules), source_path=source_path)


def load_rules(path: Path | str | None = None, *, required: bool = False) -> TagRuleSet:
    """Load ``rules.toml`` from ``path``.

    If ``path`` is ``None``, returns an empty ``TagRuleSet``.
    If ``path`` does not exist: raises ``FileNotFoundError`` when ``required`` is
    ``True``, otherwise returns an empty ``TagRuleSet``.
    """
    if path is None:
        return TagRuleSet()
    p = Path(path)
    if not p.exists():
        if required:
            raise FileNotFoundError(f"rules file not found: {p}")
        return TagRuleSet()
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"invalid UTF-8 in {p}: {exc}") from exc
    return parse_rules_toml(text, source_path=p)
