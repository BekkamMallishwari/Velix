"""Safe normalization for values crossing provider boundaries."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from enum import Enum
from pathlib import Path
from typing import Any

_MAX_DEPTH = 8
_MAX_ITEMS = 100
_MAX_STRING = 4000
_SAFE_ERROR_KEYS = frozenset(
    {
        "failure_category",
        "original_exception_type",
        "combined_failure",
        "lifecycle_cleanup_failed",
    }
)
_SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SAFE_FAILURE_CATEGORIES = frozenset(
    {"tool_error", "sandbox_execution_and_cleanup", "timeout", "cancelled", "sandbox_rejected"}
)
_MAX_SAFE_OUTPUT = 4000
_MAX_PROVIDER_PAYLOAD = 16000
_MAX_PLANNING_CONTEXT_ITEMS = 40
_CREDENTIAL_FAMILIES = (
    "AWSSECRETACCESSKEY",
    "AWSACCESSKEYID",
    "SECRETACCESSKEY",
    "ACCESSKEY",
    "APIKEY",
    "ACCESSTOKEN",
    "REFRESHTOKEN",
    "CLIENTSECRET",
    "PRIVATEKEY",
    "AUTHORIZATION",
    "PASSWORD",
    "PASSWD",
    "BEARER",
    "TOKEN",
)
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?P<key>[A-Za-z][A-Za-z0-9_-]*)"
    r"(?:\s*[\"']?\s*(?:=|:)\s*|\s+(?=[\"']))"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s,;{}\[\]\"']+)",
    re.MULTILINE,
)
_CREDENTIAL_QUOTED_ASSIGNMENT_START = re.compile(
    r"(?P<key>[A-Za-z][A-Za-z0-9_-]*)"
    r"(?:\s*[\"']?\s*(?:=|:)\s*|\s+(?=[\"']))"
    r"(?P<quote>[\"'])",
    re.MULTILINE,
)
_SECRET_PATTERNS = (
    re.compile(r"(?i)(command|cwd|workdir|path)\s*[:=]\s*([^\s,;]+)"),
    re.compile(r"(?i)(authorization|x-api-key)\s*:\s*([^\r\n]+)"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
    re.compile(r"(?<![A-Za-z0-9_])/(?:private|Users|home|tmp|var)/[^\s,;]+"),
)


def _is_credential_key(key: str) -> bool:
    normalized = re.sub(r"[^A-Za-z0-9]", "", key).upper()
    return any(family in normalized for family in _CREDENTIAL_FAMILIES)


def _redact_secret_patterns(output: str) -> str:
    """Redact known headers and assignment values, including wrapped names."""
    # A quoted credential value without a matching closing quote is ambiguous.
    # Redact the remainder of the payload from that value onward rather than
    # allowing an unterminated value to pass through the normal assignment
    # matcher.  This intentionally fails closed and also handles multiline and
    # nested JSON-like text without trying to infer the author's intended
    # structure.
    malformed_ranges: list[tuple[int, int]] = []
    for match in _CREDENTIAL_QUOTED_ASSIGNMENT_START.finditer(output):
        if not _is_credential_key(match.group("key")):
            continue
        quote = match.group("quote")
        value_start = match.end()
        cursor = value_start
        line_end = output.find("\n", value_start)
        search_end = len(output) if line_end == -1 else line_end
        closed = False
        while True:
            closing = output.find(quote, cursor)
            if closing == -1 or closing >= search_end:
                break
            backslashes = 0
            index = closing - 1
            while index >= value_start and output[index] == "\\":
                backslashes += 1
                index -= 1
            if backslashes % 2 == 0:
                closed = True
                break
            cursor = closing + 1
        if not closed:
            malformed_ranges.append((value_start, len(output)))

    if malformed_ranges:
        parts: list[str] = []
        current = 0
        for start, end in malformed_ranges:
            if start < current:
                continue
            parts.append(output[current:start])
            parts.append("[REDACTED]")
            current = end
        parts.append(output[current:])
        output = "".join(parts)

    for pattern in _SECRET_PATTERNS:
        output = pattern.sub(lambda _match: "[REDACTED]", output)
    return _CREDENTIAL_ASSIGNMENT.sub(
        lambda match: (
            f"{match.group('key')}=[REDACTED]"
            if _is_credential_key(match.group('key'))
            else match.group(0)
        ),
        output,
    )


def _safe_name(value: Any, fallback: str) -> str:
    name = getattr(value, "__name__", "")
    return name if isinstance(name, str) and _SAFE_NAME.fullmatch(name) else fallback


def provider_safe_error(_error: Any) -> str:
    """Return a fixed model-facing error; diagnostics stay internal."""
    return "Tool execution failed. See internal diagnostics."


def provider_safe_retry_context(_value: Any) -> str:
    """Return a fixed retry hint; raw failure text is internal-only."""
    raw = _value if isinstance(_value, str) else ""
    attempt = re.search(r"Previous attempt\s+(\d+)\s+failed", raw)
    prefix = f"Previous attempt {attempt.group(1)} failed. " if attempt else ""
    return f"{prefix}Review the tool result and retry safely."


def provider_safe_planning_context(value: Any) -> dict[str, Any]:
    """Project bounded repository metadata into a provider-safe context."""
    if not isinstance(value, Mapping):
        return {}
    allowed = {
        "project_name", "languages", "frameworks", "package_manager",
        "dependencies", "changed_files", "relevant_paths",
        "configuration_files", "test_locations", "note",
    }
    result: dict[str, Any] = {}
    for key in allowed:
        if key not in value:
            continue
        item = value[key]
        if isinstance(item, str):
            result[key] = _safe_output(item)
        elif isinstance(item, list):
            result[key] = [_safe_output(entry) for entry in item[:_MAX_PLANNING_CONTEXT_ITEMS]]
        elif isinstance(item, dict):
            result[key] = {
                _safe_output(name): [
                    _safe_output(entry)
                    for entry in entries[:_MAX_PLANNING_CONTEXT_ITEMS]
                ]
                for name, entries in list(item.items())[:10]
                if isinstance(name, str) and isinstance(entries, list)
            }
    return result


def provider_safe_task_step_context(step: Any) -> dict[str, Any]:
    """Project bounded, non-sensitive TaskStep metadata for a provider prompt."""
    if step is None:
        return {}
    values = {
        "step_id": getattr(step, "step_id", ""),
        "status": str(getattr(step, "status", "")),
        "dependencies": getattr(step, "dependencies", []),
        "preconditions": getattr(step, "preconditions", []),
        "relevant_files": getattr(step, "relevant_files", []),
        "relevant_directories": getattr(step, "relevant_directories", []),
        "expected_outcomes": getattr(step, "expected_outcomes", []),
        "verification_steps": getattr(step, "verification_steps", []),
        "risks": getattr(step, "risks", []),
    }
    result: dict[str, Any] = {}
    for key, value in values.items():
        if isinstance(value, str):
            result[key] = _safe_output(value)
        elif isinstance(value, (list, tuple)):
            result[key] = [_safe_output(item) for item in value[:10] if isinstance(item, str)]
    return result


def _safe_output(value: Any) -> str:
    if not isinstance(value, str):
        return "[OUTPUT_OMITTED]"
    try:
        return _redact_secret_patterns(value[:_MAX_SAFE_OUTPUT])
    except Exception:
        return "[OUTPUT_OMITTED]"


def _redact_normalized_value(value: Any) -> Any:
    """Redact strings recursively after bounded structural normalization."""
    if isinstance(value, str):
        return _safe_output(value)
    if isinstance(value, list):
        return [_redact_normalized_value(item) for item in value]
    if isinstance(value, dict):
        return {
            _safe_output(key) if isinstance(key, str) else "[NON_STRING_KEY]":
            _redact_normalized_value(item)
            for key, item in value.items()
        }
    return value


def _project_tool_result_for_provider(
    tool_name: Any, data: Any, error: Any = None
) -> dict[str, Any]:
    """Project tool data into a deliberately small, provider-safe schema."""
    if error is not None:
        return {
            "error": provider_safe_error(error),
            "details": normalize_tool_error_data(data),
        }
    if tool_name == "run_command":
        if not isinstance(data, Mapping):
            return {"result": "Tool completed."}
        try:
            exit_code = data.get("exit_code")
            safe_exit = (
                exit_code
                if isinstance(exit_code, int) and not isinstance(exit_code, bool)
                else None
            )
            return {
                "result": {
                    "exit_code": safe_exit,
                    "stdout": _safe_output(data.get("stdout")),
                }
            }
        except Exception:
            return {"result": "Tool completed; output omitted."}
    # Each registered tool gets an explicit, deliberately small schema.  Do
    # not pass a generic tool dictionary through this boundary: tool metadata
    # and future fields are internal until this policy is updated intentionally.
    if not isinstance(data, Mapping):
        return {"result": "Tool completed."}
    try:
        if tool_name == "read_file":
            return {"result": {"content": _safe_output(data.get("content"))}}
        if tool_name in {"write_file", "edit_file"}:
            return {
                "result": {
                    "message": _safe_output(data.get("message")),
                    "size": data.get("size")
                    if isinstance(data.get("size"), int)
                    and not isinstance(data.get("size"), bool)
                    else None,
                }
            }
        if tool_name == "list_directory":
            items = data.get("items")
            safe_items = []
            if isinstance(items, (list, tuple)):
                for item in items[:_MAX_ITEMS]:
                    if isinstance(item, str):
                        safe_items.append({"name": _safe_output(item), "type": "unknown"})
                        continue
                    if isinstance(item, Mapping):
                        safe_items.append(
                            {
                                "name": _safe_output(item.get("name")),
                                "type": _safe_output(item.get("type")),
                            }
                        )
            return {"result": {"items": safe_items, "has_more": bool(data.get("has_more"))}}
        if tool_name == "search_files":
            matches = data.get("matches")
            safe_matches = []
            if isinstance(matches, (list, tuple)):
                for item in matches[:_MAX_ITEMS]:
                    if isinstance(item, Mapping):
                        safe_matches.append(
                            {
                                "file": _safe_output(item.get("file")),
                                "line": (
                                    item.get("line")
                                    if isinstance(item.get("line"), int)
                                    else None
                                ),
                                "text": _safe_output(item.get("text")),
                            }
                        )
            return {"result": {"matches": safe_matches, "truncated": bool(data.get("truncated"))}}
        if tool_name == "analyze_repository":
            # Repository analysis is intentionally summarized; paths, git
            # metadata, and arbitrary analyzer extensions stay internal.
            return {
                "result": {
                    key: (
                        _safe_output(data[key])
                        if key == "project_name"
                        else _redact_normalized_value(normalize_provider_value(data[key]))
                    )
                    for key in (
                        "project_name",
                        "is_git_repository",
                        "languages",
                        "frameworks",
                        "package_manager",
                    )
                    if key in data
                }
            }
        if tool_name == "store_memory":
            return {"result": {"status": "stored"}}
        if tool_name == "delete_memory":
            return {"result": {"deleted": bool(data.get("deleted"))}}
        if tool_name == "search_memory":
            results = data.get("results")
            summary = []
            if isinstance(results, (list, tuple)):
                for item in results[:_MAX_ITEMS]:
                    if isinstance(item, Mapping):
                        summary.append(
                            {
                                "memory_type": _safe_output(item.get("memory_type")),
                                "topic": _safe_output(item.get("topic")),
                            }
                        )
            return {"result": {"results": summary}}
    except Exception:
        return {"result": "Tool completed; output omitted."}
    return {"result": "Tool completed."}


def project_tool_result_for_provider(
    tool_name: Any, data: Any, error: Any = None
) -> dict[str, Any]:
    """Apply the explicit projection and enforce a final payload-size ceiling."""
    try:
        projected = _project_tool_result_for_provider(tool_name, data, error)
        encoded = json.dumps(projected, ensure_ascii=False, allow_nan=False)
        if len(encoded) > _MAX_PROVIDER_PAYLOAD:
            return {"result": "Tool completed; output omitted because it was too large."}
        return projected
    except Exception:
        return {"result": "Tool completed; output omitted."}


def normalize_provider_value(value: Any, *, _depth: int = 0, _seen: set[int] | None = None) -> Any:
    """Return JSON-compatible data without calling arbitrary ``repr`` methods."""
    if _seen is None:
        _seen = set()
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return value[:_MAX_STRING] if isinstance(value, str) else value
    if _depth >= _MAX_DEPTH:
        return "[NESTED_VALUE_OMITTED]"
    if isinstance(value, BaseException):
        return {"type": _safe_name(type(value), "Exception")}
    if isinstance(value, Path):
        return "[PATH_OMITTED]"
    if isinstance(value, bytes):
        return f"[BYTES_OMITTED:{len(value)}]"
    if isinstance(value, Enum):
        return {"enum": _safe_name(type(value), "Enum"), "value": _safe_name(value, "EnumValue")}
    object_id = id(value)
    if object_id in _seen:
        return "[CIRCULAR_VALUE_OMITTED]"
    _seen.add(object_id)
    try:
        if isinstance(value, Mapping):
            result: dict[str, Any] = {}
            try:
                entries = value.items()
                for index, pair in enumerate(entries):
                    if index >= _MAX_ITEMS:
                        result["[ITEMS_OMITTED]"] = "[ITEM_LIMIT]"
                        break
                    try:
                        key, item = pair
                        safe_key = key if isinstance(key, str) else "[NON_STRING_KEY]"
                        result[safe_key[:200]] = normalize_provider_value(
                            item, _depth=_depth + 1, _seen=_seen
                        )
                    except Exception:
                        result["[ITEM_OMITTED]"] = "[UNSAFE_VALUE]"
            except Exception:
                return {"[MAPPING_OMITTED]": "[UNSAFE_VALUE]"}
            return result
        if isinstance(value, (list, tuple, set, frozenset)) or (
            isinstance(value, Iterable) and not isinstance(value, (str, bytes))
        ):
            try:
                normalized = [
                    normalize_provider_value(item, _depth=_depth + 1, _seen=_seen)
                    for index, item in enumerate(value)
                    if index < _MAX_ITEMS
                ]
            except Exception:
                return "[COLLECTION_OMITTED]"
            if isinstance(value, (set, frozenset)):
                normalized.sort(
                    key=lambda item: json.dumps(
                        item, sort_keys=True, allow_nan=False, default=lambda _: "[UNSAFE]"
                    )
                )
            return normalized
        return f"[UNSUPPORTED_{_safe_name(type(value), 'OBJECT')}]"
    finally:
        _seen.discard(object_id)


def normalize_tool_error_data(value: Any) -> dict[str, Any]:
    """Normalize only the allowlisted diagnostic fields of a tool error."""
    if not isinstance(value, Mapping):
        return {"failure_category": "tool_error"}
    selected: dict[str, Any] = {}
    try:
        for key in _SAFE_ERROR_KEYS:
            if key in value:
                try:
                    selected[key] = value[key]
                except Exception:
                    continue
    except Exception:
        return {"failure_category": "tool_error"}
    category = selected.get("failure_category")
    selected = {
        "failure_category": (
            category
            if isinstance(category, str) and category in _SAFE_FAILURE_CATEGORIES
            else "tool_error"
        )
    }
    normalized = normalize_provider_value(selected)
    try:
        json.dumps(normalized, allow_nan=False)
    except (TypeError, ValueError):
        return {"failure_category": "tool_error"}
    return normalized or {"failure_category": "tool_error"}
