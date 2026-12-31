"""Loading, validation, sanitisation, and template rendering for ``[layout]``.

Layout templates share ``rules.toml`` with ``[tags.<facet>]`` tag rules
(see ADR-0004). Supports both nested ``[layout.document]`` tables and dotted
keys like ``"document.school" = "..."`` inside ``[layout]``.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .tags_rules import (
    TagRuleSet,
    _compile_pattern,
    _contains_token_sequence,
    _match_compiled_pattern,
    _path_segments_tokens,
    parse_rules_toml,
    tokenize,
)

DOCUMENT_CATEGORIES: tuple[str, ...] = ("school", "job", "topic")

DEFAULT_LAYOUT: dict[str, str] = {
    "photo": "Photos/{year}/{year}-{month}{ event?}",
    "video": "Videos/Home/{year}/{year}-{month}{ event?}",
    "video.movie": "Videos/Movies/{title} ({year})",
    "video.tv": "Videos/TV/{show}/Season {season}",
    "music": "Music/{album_artist}/{album}{ ({year?})}",
    "document.school": "Documents/School/{school}/{subpath?}",
    "document.job": "Documents/Work/{job}/{subpath?}",
    "document.topic": "Documents/Personal/{topic}/{year}/{subpath?}",
    "software": "Software/{subpath?}",
    "code": "Code/{atomic_name}",
    "bundle": "Bundles/{atomic_name}",
}

_ILLEGAL_CHARS_RE = re.compile(r'[/\\:*?"<>|]')
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_TRAILING_DOTS_SPACE_RE = re.compile(r"[\s.]+$")
# Common file systems allow 255 bytes per name; the rest is room for template text.
_MAX_VALUE_BYTES = 200
_PLACEHOLDER_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
_SIMPLE_OPTIONAL_RE = re.compile(r"^(\s*)([a-zA-Z][a-zA-Z0-9_-]*)\?(\s*)$")


def sanitize_segment(text: str) -> str:
    """Sanitise a single path segment for cross-platform safety."""
    cleaned = _CONTROL_CHARS_RE.sub("", text)
    cleaned = _ILLEGAL_CHARS_RE.sub("_", cleaned)
    cleaned = cleaned.strip().strip(".").strip()
    if cleaned in ("", ".", ".."):
        return ""
    return cleaned


def _trim_value(value: str) -> str:
    """Cut a sanitised value to the byte limit at a character boundary."""
    encoded = value.encode("utf-8")
    if len(encoded) <= _MAX_VALUE_BYTES:
        return value
    cut = encoded[:_MAX_VALUE_BYTES].decode("utf-8", errors="ignore")
    return _TRAILING_DOTS_SPACE_RE.sub("", cut)


def sanitize_subpath(subpath: str) -> str:
    """Sanitise a relative multi-segment directory path."""
    if not subpath:
        return ""
    parts = PurePosixPath(subpath.replace("\\", "/")).parts
    cleaned: list[str] = []
    for part in parts:
        if part in ("", ".", "/", ".."):
            continue
        seg = sanitize_segment(part)
        if seg:
            cleaned.append(seg)
    return "/".join(cleaned)


def sanitize_filename(filename: str) -> str:
    """Sanitise a filename while preserving valid extensions and leading dots."""
    cleaned = _CONTROL_CHARS_RE.sub("", filename)
    cleaned = _ILLEGAL_CHARS_RE.sub("_", cleaned)
    cleaned = cleaned.strip().rstrip(".").strip()
    if cleaned in ("", ".", ".."):
        return "_"
    return cleaned


@dataclass(frozen=True)
class LiteralToken:
    text: str


@dataclass(frozen=True)
class PlaceholderToken:
    name: str
    optional: bool = False
    prefix: str = ""
    suffix: str = ""


TemplateToken = LiteralToken | PlaceholderToken


@dataclass(frozen=True)
class CompiledTemplate:
    """Parsed and validated directory template from ``[layout]``."""

    raw: str
    tokens: tuple[TemplateToken, ...]

    @property
    def required_placeholders(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for tok in self.tokens:
            if isinstance(tok, PlaceholderToken) and not tok.optional:
                seen.setdefault(tok.name, None)
        return tuple(seen)

    @property
    def optional_placeholders(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for tok in self.tokens:
            if isinstance(tok, PlaceholderToken) and tok.optional:
                seen.setdefault(tok.name, None)
        return tuple(seen)

    def render(self, values: Mapping[str, str | None]) -> tuple[str | None, tuple[str, ...]]:
        """Render the template into a clean relative POSIX directory path.

        Returns ``(rendered_dir, missing_required)``. When any required
        placeholder is absent or sanitises to empty, ``rendered_dir`` is
        ``None`` and ``missing_required`` lists the missing names in order.
        """
        chunks: list[str] = []
        missing: dict[str, None] = {}

        for tok in self.tokens:
            if isinstance(tok, LiteralToken):
                chunks.append(tok.text)
                continue

            raw_val = values.get(tok.name)
            if raw_val is None:
                val = ""
            elif tok.name == "subpath":
                val = sanitize_subpath(raw_val)
            else:
                val = sanitize_segment(raw_val)
                if tok.name != "atomic_name":  # an existing folder keeps its name
                    val = _trim_value(val)

            if not val:
                if tok.optional:
                    continue
                missing.setdefault(tok.name, None)
                continue

            chunks.append(tok.prefix + val + tok.suffix)

        if missing:
            return None, tuple(missing)

        raw_path = "".join(chunks).replace("\\", "/")
        segments: list[str] = []
        for part in raw_path.split("/"):
            seg = part.strip().strip(".").strip()
            if seg in ("", ".", ".."):
                continue
            segments.append(seg)
        return "/".join(segments), ()


def _parse_placeholder_block(inner: str, label: str) -> PlaceholderToken:
    if not inner:
        raise ValueError(f"invalid template {label}: empty placeholder '{{}}'")

    if "{" in inner or "}" in inner:
        open_idx = inner.find("{")
        close_idx = inner.find("}", open_idx + 1)
        if open_idx == -1 or close_idx == -1:
            raise ValueError(f"invalid template {label}: unbalanced braces in '{{{inner}}}'")
        prefix = inner[:open_idx]
        nested = inner[open_idx + 1 : close_idx]
        suffix = inner[close_idx + 1 :]
        if "{" in nested or "}" in nested or "{" in suffix or "}" in suffix:
            raise ValueError(f"invalid template {label}: invalid nested braces in '{{{inner}}}'")
        if not nested.endswith("?"):
            raise ValueError(
                f"invalid template {label}: nested placeholder '{{{nested}}}' must be optional"
            )
        name_raw = nested[:-1]
        if not _PLACEHOLDER_NAME_RE.match(name_raw):
            raise ValueError(
                f"invalid template {label}: invalid placeholder name {name_raw!r}"
            )
        return PlaceholderToken(
            name=name_raw.lower(),
            optional=True,
            prefix=prefix,
            suffix=suffix,
        )

    if inner.endswith("?"):
        match = _SIMPLE_OPTIONAL_RE.match(inner)
        if not match:
            raise ValueError(
                f"invalid template {label}: invalid optional placeholder '{{{inner}}}'"
            )
        prefix, name_raw, suffix = match.groups()
        return PlaceholderToken(
            name=name_raw.lower(),
            optional=True,
            prefix=prefix,
            suffix=suffix,
        )

    if not _PLACEHOLDER_NAME_RE.match(inner):
        raise ValueError(f"invalid template {label}: invalid placeholder name {inner!r}")
    return PlaceholderToken(name=inner.lower(), optional=False)


def parse_template(raw: str, *, label: str = "") -> CompiledTemplate:
    """Parse and validate a ``[layout]`` directory template string."""
    ctx = label or repr(raw)
    if not isinstance(raw, str):
        raise ValueError(f"invalid template {ctx}: expected a string")
    if not raw.strip():
        raise ValueError(f"invalid template {ctx}: template cannot be empty")

    tokens: list[TemplateToken] = []
    literal_buf: list[str] = []
    i = 0
    n = len(raw)

    while i < n:
        ch = raw[i]
        if ch == "}":
            raise ValueError(f"invalid template {ctx}: unbalanced '}}'")
        if ch == "{":
            if literal_buf:
                tokens.append(LiteralToken("".join(literal_buf)))
                literal_buf.clear()

            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if raw[j] == "{":
                    depth += 1
                elif raw[j] == "}":
                    depth -= 1
                j += 1
            if depth != 0:
                raise ValueError(f"invalid template {ctx}: unbalanced '{{'")

            inner = raw[i + 1 : j - 1]
            tokens.append(_parse_placeholder_block(inner, ctx))
            i = j
        else:
            literal_buf.append(ch)
            i += 1

    if literal_buf:
        tokens.append(LiteralToken("".join(literal_buf)))

    return CompiledTemplate(raw=raw, tokens=tuple(tokens))


_ALLOWED_OVERRIDE_KEYS: frozenset[str] = frozenset({"match", "tags", "to"})


@dataclass(frozen=True)
class OverrideRule:
    """A single ``[[override]]`` placement rule loaded from ``rules.toml``."""

    index: int
    match: tuple[str, ...]
    tags: tuple[tuple[str, str, str], ...]
    to: str
    template: CompiledTemplate
    _compiled_match: tuple[tuple[tuple[str, ...], ...], ...]

    @property
    def label(self) -> str:
        return f"override[{self.index}]"

    @property
    def requires_tags(self) -> bool:
        return bool(self.tags)

    def matches_path(self, rel_path: str) -> bool:
        """Return ``True`` when ``match`` matches ``rel_path`` (or is omitted)."""
        if not self._compiled_match:
            return True
        path_tokens = _path_segments_tokens(rel_path)
        return any(
            _match_compiled_pattern(compiled, path_tokens)
            for compiled in self._compiled_match
        )

    def match_anchor_trim_index(self, dir_segments: Sequence[str]) -> int | None:
        """Return the index after the matched anchor directory segment, or ``None``."""
        if not dir_segments or not self._compiled_match:
            return None
        seg_tokens = [tokenize(seg) for seg in dir_segments]
        n = len(seg_tokens)
        best_end: int | None = None
        for compiled in self._compiled_match:
            m = len(compiled)
            if m == 0 or m > n:
                continue
            for i in range(n - m + 1):
                if all(
                    _contains_token_sequence(seg_tokens[i + j], compiled[j])
                    for j in range(m)
                ):
                    end = i + m
                    if best_end is None or end < best_end:
                        best_end = end
                    break
        return best_end

    def matches_tags(self, resolved_facets: Mapping[str, Sequence[str]]) -> bool:
        """Return ``True`` when all ``tags`` conditions match ``resolved_facets``."""
        if not self.tags:
            return True
        for facet, _value, value_norm in self.tags:
            vals = resolved_facets.get(facet)
            if not vals or not any(v.casefold() == value_norm for v in vals):
                return False
        return True

    def matches(
        self,
        rel_path: str,
        resolved_facets: Mapping[str, Sequence[str]] | None = None,
    ) -> bool:
        """Return ``True`` when both ``match`` and ``tags`` conditions are satisfied."""
        if not self.matches_path(rel_path):
            return False
        if self.tags:
            if resolved_facets is None:
                return False
            return self.matches_tags(resolved_facets)
        return True


@dataclass(frozen=True)
class OrganizeConfig:
    """Unified organiser configuration loaded from ``rules.toml``."""

    layout: dict[str, str]
    templates: dict[str, CompiledTemplate]
    tag_rules: TagRuleSet
    overrides: tuple[OverrideRule, ...] = ()
    source_path: Path | None = None


def default_organize_config(*, source_path: Path | None = None) -> OrganizeConfig:
    """Return built-in ``[layout]`` defaults with an empty ``TagRuleSet``."""
    layout = dict(DEFAULT_LAYOUT)
    templates = {k: parse_template(v, label=f"[layout] {k!r}") for k, v in layout.items()}
    return OrganizeConfig(
        layout=layout,
        templates=templates,
        tag_rules=TagRuleSet(source_path=source_path),
        source_path=source_path,
    )


def _extract_layout_overrides(raw_layout: object, where: str) -> dict[str, str]:
    if raw_layout is None:
        return {}
    if not isinstance(raw_layout, dict):
        raise ValueError(f"invalid [layout] section{where}: expected a table")

    overrides: dict[str, str] = {}
    for key, val in raw_layout.items():
        if not key or not key.strip():
            raise ValueError(f"invalid [layout] key {key!r}{where}: key cannot be empty")
        norm_key = key.strip().lower()
        if isinstance(val, str):
            overrides[norm_key] = val
        elif isinstance(val, dict):
            for subkey, subval in val.items():
                if not subkey or not subkey.strip():
                    raise ValueError(
                        f"invalid [layout.{norm_key}] key {subkey!r}{where}: key cannot be empty"
                    )
                if not isinstance(subval, str):
                    raise ValueError(
                        f"invalid [layout.{norm_key}] entry {subkey!r}{where}: expected a string"
                    )
                full_key = f"{norm_key}.{subkey.strip().lower()}"
                if full_key in overrides:
                    raise ValueError(f"duplicate [layout] key {full_key!r}{where}")
                overrides[full_key] = subval
        else:
            raise ValueError(
                f"invalid [layout] entry {key!r}{where}: expected a string or table"
            )
    return overrides


def _extract_overrides(raw_overrides: object, where: str) -> tuple[OverrideRule, ...]:
    if raw_overrides is None:
        return ()
    if not isinstance(raw_overrides, list):
        raise ValueError(
            f"invalid [[override]] section{where}: expected an array of tables"
        )

    rules: list[OverrideRule] = []
    for idx, entry in enumerate(raw_overrides, start=1):
        label = f"[[override]] #{idx}{where}"
        if not isinstance(entry, dict):
            raise ValueError(f"invalid {label}: expected a table")

        unknown = sorted(set(entry.keys()) - _ALLOWED_OVERRIDE_KEYS)
        if unknown:
            raise ValueError(
                f"invalid {label}: unknown key(s): {', '.join(unknown)}"
            )

        raw_to = entry.get("to")
        if not isinstance(raw_to, str) or not raw_to.strip():
            raise ValueError(f"invalid {label}: 'to' must be a non-empty string")
        template = parse_template(raw_to, label=f"{label} 'to'")

        match_patterns: list[str] = []
        compiled_match: list[tuple[tuple[str, ...], ...]] = []
        raw_match = entry.get("match")
        if raw_match is not None:
            if not isinstance(raw_match, list) or not raw_match:
                raise ValueError(
                    f"invalid {label}: 'match' must be a non-empty list of strings"
                )
            for item in raw_match:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(
                        f"invalid {label}: all 'match' entries must be non-empty strings"
                    )
                pat = item.strip()
                try:
                    compiled = _compile_pattern(pat)
                except ValueError as exc:
                    raise ValueError(f"invalid {label}: {exc}") from exc
                match_patterns.append(pat)
                compiled_match.append(compiled)

        tag_conditions: list[tuple[str, str, str]] = []
        raw_tags = entry.get("tags")
        if raw_tags is not None:
            if not isinstance(raw_tags, dict) or not raw_tags:
                raise ValueError(
                    f"invalid {label}: 'tags' must be a non-empty table"
                )
            for facet_raw, val_raw in raw_tags.items():
                if not isinstance(facet_raw, str) or not facet_raw.strip():
                    raise ValueError(
                        f"invalid {label}: 'tags' facet names must be non-empty strings"
                    )
                if not isinstance(val_raw, str) or not val_raw.strip():
                    raise ValueError(
                        f"invalid {label}: 'tags' value for {facet_raw!r} must be a non-empty string"
                    )
                facet = facet_raw.strip().lower()
                value = val_raw.strip()
                tag_conditions.append((facet, value, value.casefold()))

        if not match_patterns and not tag_conditions:
            raise ValueError(
                f"invalid {label}: must specify at least one of 'match' or 'tags'"
            )

        rules.append(
            OverrideRule(
                index=idx,
                match=tuple(match_patterns),
                tags=tuple(tag_conditions),
                to=raw_to,
                template=template,
                _compiled_match=tuple(compiled_match),
            )
        )
    return tuple(rules)


def parse_organize_rules_toml(
    text: str, *, source_path: Path | None = None
) -> OrganizeConfig:
    """Parse ``[layout]``, ``[[override]]``, and ``[tags.<facet>]`` from TOML text."""
    where = f" in {source_path}" if source_path is not None else ""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid TOML{where}: {exc}") from exc

    tag_rules = parse_rules_toml(text, source_path=source_path)
    layout_overrides = _extract_layout_overrides(data.get("layout"), where)
    override_rules = _extract_overrides(data.get("override"), where)

    layout = dict(DEFAULT_LAYOUT)
    layout.update(layout_overrides)
    templates = {
        k: parse_template(v, label=f"[layout] {k!r}{where}") for k, v in layout.items()
    }
    return OrganizeConfig(
        layout=layout,
        templates=templates,
        tag_rules=tag_rules,
        overrides=override_rules,
        source_path=source_path,
    )


def load_organize_rules(
    path: Path | str | None = None, *, required: bool = False
) -> OrganizeConfig:
    """Load unified ``rules.toml`` (``[layout]`` + ``[tags.<facet>]``).

    When ``path`` is ``None`` returns built-in defaults. When ``path`` does not
    exist, raises ``FileNotFoundError`` if ``required`` is ``True`` and otherwise
    returns built-in defaults.
    """
    if path is None:
        return default_organize_config()
    p = Path(path)
    if not p.exists():
        if required:
            raise FileNotFoundError(f"rules file not found: {p}")
        return default_organize_config()
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"invalid UTF-8 in {p}: {exc}") from exc
    return parse_organize_rules_toml(text, source_path=p)
