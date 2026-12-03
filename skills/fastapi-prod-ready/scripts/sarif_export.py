from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
SARIF_VERSION = "2.1.0"
TOOL_NAME = "fastapi-prod-ready"
TOOL_INFO_URI = "https://github.com/tuvatechvalley/fastapi-prod-ready"

LEVEL_TO_SARIF: dict[str, str] = {
    "blocking": "error",
    "warning": "warning",
    "manual": "note",
}

LEVEL_TO_SECURITY_SEVERITY: dict[str, str] = {
    "blocking": "8.0",
    "warning": "5.0",
    "manual": "2.0",
}

_FILE_LINE_RE = re.compile(
    r"^(?P<path>[^:\r\n]+?):(?P<line>\d+)(?:\s*\((?P<symbol>.+)\))?$"
)
_URL_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


def _normalize_uri(raw_path: str) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    return cleaned or "."


def _parse_location(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if not text:
        return {"physicalLocation": {"artifactLocation": {"uri": "."}}}

    if _URL_PREFIX_RE.match(text):
        return {
            "physicalLocation": {"artifactLocation": {"uri": "."}},
            "logicalLocations": [{"fullyQualifiedName": text, "kind": "endpoint"}],
        }

    match = _FILE_LINE_RE.match(text)
    if match:
        uri = _normalize_uri(match.group("path"))
        line_num = max(1, int(match.group("line")))
        location: dict[str, Any] = {
            "physicalLocation": {
                "artifactLocation": {"uri": uri},
                "region": {"startLine": line_num},
            }
        }
        symbol = match.group("symbol")
        if symbol and symbol.strip():
            location["logicalLocations"] = [
                {"name": symbol.strip(), "kind": "member"}
            ]
        return location

    # Dosya yolu gibi görünüyorsa satırsız physicalLocation, aksi halde logicalLocation
    if "/" in text or "\\" in text or "." in text:
        return {"physicalLocation": {"artifactLocation": {"uri": _normalize_uri(text)}}}

    return {
        "physicalLocation": {"artifactLocation": {"uri": "."}},
        "logicalLocations": [{"name": text}],
    }


def _extract_item(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        return dict(item)
    if hasattr(item, "to_dict") and callable(item.to_dict):
        return dict(item.to_dict())
    raise TypeError(f"Unsupported finding object: {type(item)!r}")


def findings_to_sarif(
    findings: Iterable[Any],
    *,
    tool_version: str = "0.3.0",
) -> dict[str, Any]:
    rules_by_id: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for raw_item in findings:
        item = _extract_item(raw_item)
        level = str(item.get("level", "")).lower()
        sarif_level = LEVEL_TO_SARIF.get(level)
        # 'ok' (geçen) kontroller SARIF alarmı olarak üretilmez.
        if sarif_level is None:
            continue

        rule_id = str(item.get("id", "unknown-rule"))
        section = str(item.get("section", "General"))
        title = str(item.get("title", rule_id))
        detail = str(item.get("detail", ""))
        fix = str(item.get("fix", ""))

        if rule_id not in rules_by_id:
            rules_by_id[rule_id] = {
                "id": rule_id,
                "shortDescription": {"text": title},
                "fullDescription": {"text": detail or title},
                "help": {
                    "text": fix or title,
                    "markdown": f"**Section:** {section}\n\n**Fix:** {fix or title}",
                },
                "defaultConfiguration": {"level": sarif_level},
                "properties": {
                    "tags": [section, f"level:{level}"],
                    "problem.severity": sarif_level,
                    "security-severity": LEVEL_TO_SECURITY_SEVERITY[level],
                },
            }

        message_parts = [part for part in (title, detail) if part]
        message_text = " — ".join(message_parts)
        if fix:
            message_text = f"{message_text} (Fix: {fix})"

        raw_locations = item.get("locations") or []
        if isinstance(raw_locations, str):
            raw_locations = [raw_locations]

        if raw_locations:
            for loc in raw_locations:
                results.append(
                    {
                        "ruleId": rule_id,
                        "level": sarif_level,
                        "message": {"text": message_text},
                        "locations": [_parse_location(str(loc))],
                    }
                )
        else:
            results.append(
                {
                    "ruleId": rule_id,
                    "level": sarif_level,
                    "message": {"text": message_text},
                    "locations": [{"physicalLocation": {"artifactLocation": {"uri": "."}}}],
                }
            )

    return {
        "$schema": SARIF_SCHEMA,
        "version": SARIF_VERSION,
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": TOOL_NAME,
                        "informationUri": TOOL_INFO_URI,
                        "version": tool_version,
                        "rules": list(rules_by_id.values()),
                    }
                },
                "results": results,
            }
        ],
    }


def write_sarif_report(
    findings: Iterable[Any],
    output_path: Path,
    *,
    tool_version: str = "0.3.0",
) -> Path:
    payload = findings_to_sarif(findings, tool_version=tool_version)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return output_path
