"""Loading, validation, sanitisation, and template rendering for ``[layout]``.

Layout templates share ``rules.toml`` with ``[tags.<facet>]`` tag rules
(see ADR-0004). Supports both nested ``[layout.document]`` tables and dotted
keys like ``"document.school" = "..."`` inside ``[layout]``.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .tags_rules import TagRuleSet, parse_rules_toml

DOCUMENT_CATEGORIES: tuple[str, ...] = ("school", "job", "topic")

DEFAULT_LAYOUT: dict[str, str] = {
    "photo": "Photos/{year}/{year}-{month}{ event?}",
    "video": "Videos/Home/{year}/{year}-{month}{ event?}",
    "music": "Music/{album_artist}/{album}{ ({year?})}",
    "document.school": "Documents/School/{school}/{subpath?}",
    "document.job": "Documents/Work/{job}/{subpath?}",
    "document.topic": "Documents/Personal/{topic}/{year}/{subpath?}",
    "software": "Software/{subpath?}",
    "code": "Code/{project}",
    "bundle": "Bundles/{name}",
}

_ILLEGAL_CHARS_RE = re.compile(r'[/\\:*?"<>|]')
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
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


@dataclass(frozen=True)
class OrganizeConfig:
    """Unified organiser configuration loaded from ``rules.toml``."""

    layout: dict[str, str]
    templates: dict[str, CompiledTemplate]
    tag_rules: TagRuleSet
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


def parse_organize_rules_toml(
    text: str, *, source_path: Path | None = None
) -> OrganizeConfig:
    """Parse ``[layout]`` overrides and ``[tags.<facet>]`` rules from TOML text."""
    where = f" in {source_path}" if source_path is not None else ""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid TOML{where}: {exc}") from exc

    tag_rules = parse_rules_toml(text, source_path=source_path)
    overrides = _extract_layout_overrides(data.get("layout"), where)

    layout = dict(DEFAULT_LAYOUT)
    layout.update(overrides)
    templates = {
        k: parse_template(v, label=f"[layout] {k!r}{where}") for k, v in layout.items()
    }
    return OrganizeConfig(
        layout=layout,
        templates=templates,
        tag_rules=tag_rules,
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
