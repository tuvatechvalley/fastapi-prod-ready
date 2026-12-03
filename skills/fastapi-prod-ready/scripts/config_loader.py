from __future__ import annotations

import fnmatch
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_FILENAME = ".fastapi-prod-ready.toml"
VALID_FAIL_ON = frozenset({"blocking", "warning"})
VALID_KEYS = frozenset(
    {
        "ignore",
        "ignore_paths",
        "per_file_ignores",
        "fail_on",
        "skip_migrations",
        "migrations_since",
    }
)

_LOC_PATH_RE = re.compile(r"^(?P<path>[^:\r\n]+?):\d+(?:\s*\(.+\))?$")
_URL_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


class ConfigError(ValueError):
    """Raised when a .fastapi-prod-ready.toml or pyproject.toml config is invalid."""


@dataclass(frozen=True)
class AuditConfig:
    source: str | None = None
    ignore: tuple[str, ...] = ()
    ignore_paths: tuple[str, ...] = ()
    per_file_ignores: dict[str, tuple[str, ...]] = field(default_factory=dict)
    fail_on: str = "blocking"
    skip_migrations: bool = False
    migrations_since: str | None = None


def _normalize_rel(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _extract_location_path(loc: str) -> str | None:
    text = loc.strip()
    if not text or _URL_PREFIX_RE.match(text):
        return None
    match = _LOC_PATH_RE.match(text)
    if match:
        return _normalize_rel(match.group("path"))
    if "/" in text or "\\" in text or "." in text:
        return _normalize_rel(text)
    return None


def _parse_str_list(data: dict[str, Any], key: str, source: str) -> tuple[str, ...]:
    value = data.get(key)
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{source}: '{key}' must be a list of strings.")
    return tuple(v.strip() for v in value if v.strip())


def _parse_per_file_ignores(
    data: dict[str, Any], source: str
) -> dict[str, tuple[str, ...]]:
    raw = data.get("per_file_ignores")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{source}: 'per_file_ignores' must be a table.")
    parsed: dict[str, tuple[str, ...]] = {}
    for pattern, rules in raw.items():
        if (
            not isinstance(pattern, str)
            or not isinstance(rules, list)
            or not all(isinstance(r, str) for r in rules)
        ):
            raise ConfigError(
                f"{source}: 'per_file_ignores[{pattern!r}]' must be a list of rule IDs."
            )
        parsed[_normalize_rel(pattern)] = tuple(r.strip() for r in rules if r.strip())
    return parsed


def _build_config(data: dict[str, Any], source: str) -> AuditConfig:
    unknown = sorted(set(data.keys()) - VALID_KEYS)
    if unknown:
        raise ConfigError(
            f"{source}: unknown configuration key(s): {', '.join(unknown)}."
        )

    fail_on = data.get("fail_on", "blocking")
    if not isinstance(fail_on, str) or fail_on not in VALID_FAIL_ON:
        raise ConfigError(
            f"{source}: 'fail_on' must be one of {sorted(VALID_FAIL_ON)}."
        )

    skip_migrations = data.get("skip_migrations", False)
    if not isinstance(skip_migrations, bool):
        raise ConfigError(f"{source}: 'skip_migrations' must be a boolean.")

    migrations_since = data.get("migrations_since")
    if migrations_since is not None:
        if not isinstance(migrations_since, str):
            raise ConfigError(f"{source}: 'migrations_since' must be a string.")
        migrations_since = migrations_since.strip() or None

    return AuditConfig(
        source=source,
        ignore=_parse_str_list(data, "ignore", source),
        ignore_paths=tuple(
            _normalize_rel(p) for p in _parse_str_list(data, "ignore_paths", source)
        ),
        per_file_ignores=_parse_per_file_ignores(data, source),
        fail_on=fail_on,
        skip_migrations=skip_migrations,
        migrations_since=migrations_since,
    )


def load_config(project_root: Path, config_path: Path | None = None) -> AuditConfig:
    if config_path is not None:
        if not config_path.is_file():
            raise ConfigError(f"Config file not found: {config_path}")
        try:
            raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{config_path}: invalid TOML ({exc})") from exc
        section = (
            raw.get("tool", {}).get("fastapi-prod-ready", {})
            if config_path.name == "pyproject.toml"
            else raw
        )
        if not isinstance(section, dict):
            raise ConfigError(f"{config_path}: configuration root must be a table.")
        return _build_config(section, str(config_path))

    dedicated = project_root / DEFAULT_CONFIG_FILENAME
    if dedicated.is_file():
        try:
            raw = tomllib.loads(dedicated.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{dedicated.name}: invalid TOML ({exc})") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"{dedicated.name}: configuration root must be a table.")
        return _build_config(raw, dedicated.name)

    pyproject = project_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            raw = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"pyproject.toml: invalid TOML ({exc})") from exc
        tool_section = raw.get("tool")
        if isinstance(tool_section, dict) and "fastapi-prod-ready" in tool_section:
            section = tool_section["fastapi-prod-ready"]
            if not isinstance(section, dict):
                raise ConfigError(
                    "pyproject.toml: [tool.fastapi-prod-ready] must be a table."
                )
            return _build_config(section, "pyproject.toml [tool.fastapi-prod-ready]")

    return AuditConfig()


def _matches_any(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(path, pat) for pat in patterns)


def apply_config_filters(
    findings: list[Any],
    config: AuditConfig,
) -> tuple[list[Any], list[dict[str, str]]]:
    """Filter findings using AuditConfig and return (remaining_findings, config_accepted)."""
    if not (config.ignore or config.ignore_paths or config.per_file_ignores):
        return findings, []

    ignored_ids = set(config.ignore)
    source_label = config.source or DEFAULT_CONFIG_FILENAME
    kept: list[Any] = []
    accepted: list[dict[str, str]] = []

    for finding in findings:
        if finding.level == "ok":
            kept.append(finding)
            continue

        if finding.id in ignored_ids:
            accepted.append(
                {
                    "location": source_label,
                    "reason": f"config ignore: {finding.id}",
                }
            )
            continue

        if not finding.locations:
            kept.append(finding)
            continue

        remaining_locs: list[str] = []
        suppressed_locs: list[str] = []
        for loc in finding.locations:
            rel_path = _extract_location_path(loc)
            if rel_path is None:
                remaining_locs.append(loc)
                continue

            if config.ignore_paths and _matches_any(rel_path, config.ignore_paths):
                suppressed_locs.append(loc)
                continue

            per_file_suppressed = False
            for pattern, rule_ids in config.per_file_ignores.items():
                if finding.id in rule_ids and fnmatch.fnmatch(rel_path, pattern):
                    per_file_suppressed = True
                    break

            if per_file_suppressed:
                suppressed_locs.append(loc)
            else:
                remaining_locs.append(loc)

        for sloc in suppressed_locs:
            accepted.append(
                {
                    "location": sloc,
                    "reason": f"config ({source_label}): suppressed {finding.id}",
                }
            )

        if remaining_locs:
            if len(remaining_locs) == len(finding.locations):
                kept.append(finding)
            else:
                kept.append(replace(finding, locations=remaining_locs))

    return kept, accepted


def should_fail(counts: dict[str, int], fail_on: str, no_fail: bool = False) -> bool:
    if no_fail:
        return False
    blocking = int(counts.get("blocking", 0))
    warning = int(counts.get("warning", 0))
    if fail_on == "warning":
        return (blocking + warning) > 0
    return blocking > 0
