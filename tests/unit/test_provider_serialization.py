from enum import Enum
from pathlib import Path

from velix_agent.core.message import ToolResultPart
from velix_agent.providers.gemini import _tool_result_to_response_value
from velix_agent.providers.serialization import (
    normalize_provider_value,
    normalize_tool_error_data,
    project_tool_result_for_provider,
)


class _Kind(Enum):
    VALUE = "secret-value"


def test_normalization_handles_nested_unsupported_and_circular_values() -> None:
    value: dict[str, object] = {
        "exception": ValueError("password=not-for-provider"),
        "path": Path("/home/user/private.txt"),
        "bytes": b"secret",
        "enum": _Kind.VALUE,
        "nested": [{"ok": True}],
    }
    value["cycle"] = value

    normalized = normalize_provider_value(value)

    assert normalized["exception"] == {"type": "ValueError"}
    assert normalized["path"] == "[PATH_OMITTED]"
    assert normalized["bytes"] == "[BYTES_OMITTED:6]"
    assert normalized["cycle"] == "[CIRCULAR_VALUE_OMITTED]"
    assert "not-for-provider" not in repr(normalized)


def test_gemini_error_details_are_allowlisted() -> None:
    data = {
        "failure_category": "sandbox_execution_and_cleanup",
        "original_exception_type": "ValueError",
        "original_exception_message": "token=secret-value",
        "cleanup_diagnostics": {"message": "/opt/private/secret"},
        "command": ["tool", "password=secret-value"],
        "combined_failure": True,
    }

    payload = _tool_result_to_response_value(data, "command failed")

    assert payload["details"] == {
        "failure_category": "sandbox_execution_and_cleanup",
    }
    assert "secret-value" not in repr(payload)


def test_openrouter_error_serialization_normalizes_raw_exception() -> None:
    part = ToolResultPart(
        tool_name="run_command",
        error="command failed",
        data={"exception": ValueError("password=secret-value")},
    )

    # Exercise the same normalized structure OpenRouter places in its tool message.
    from velix_agent.providers.serialization import normalize_tool_error_data

    payload = normalize_tool_error_data(part.data)
    assert payload == {"failure_category": "tool_error"}
    assert "secret-value" not in repr(payload)


def test_run_command_projection_redacts_sensitive_output_and_omits_metadata() -> None:
    secret = "COMMAND=/private/secret TOKEN=abc apiKey=xyz password=hunter2"
    payload = project_tool_result_for_provider(
        "run_command",
        {
            "command": ["sh", secret],
            "stdout": secret,
            "stderr": "Authorization: Bearer abc.def",
            "diagnostics": {"cleanup": "/private/cleanup"},
        },
    )
    rendered = repr(payload)
    assert "/private/secret" not in rendered
    assert "abc" not in rendered
    assert "hunter2" not in rendered
    assert "Authorization" not in rendered
    assert "cleanup" not in rendered
    assert "[REDACTED]" in rendered


def test_failure_category_is_closed_and_execution_id_is_omitted() -> None:
    payload = normalize_tool_error_data(
        {"failure_category": "COMMAND=/private/secret TOKEN=abc", "execution_id": "secret"}
    )
    assert payload == {"failure_category": "tool_error"}


def test_non_command_tool_projections_are_explicit_and_bounded() -> None:
    cases = {
        "write_file": {"message": "wrote /private/secret", "size": 4, "metadata": "omit"},
        "edit_file": {"message": "edited /Users/private", "metadata": "omit"},
        "list_directory": {"items": [{"name": "a", "type": "file", "secret": "omit"}]},
        "search_files": {"matches": [{"file": "/private/x", "line": 2, "text": "token=x"}]},
        "analyze_repository": {
            "project_name": "demo",
            "languages": ["Python"],
            "repository_root": "/private/root",
        },
        "store_memory": {"id": "internal-id", "status": "stored"},
        "delete_memory": {"deleted": True, "memory_id": "internal-id"},
        "search_memory": {"results": [{"topic": "safe", "secret": "omit"}]},
    }
    for name, data in cases.items():
        payload = project_tool_result_for_provider(name, data)
        rendered = repr(payload)
        assert len(repr(payload)) <= 16_000
        assert "internal-id" not in rendered
        assert "/private/" not in rendered
        assert "secret" not in rendered


def test_projection_fails_closed_for_hostile_mapping() -> None:
    class Hostile(dict):
        def get(self, key, default=None):
            raise RuntimeError(key)

    assert project_tool_result_for_provider("search_memory", Hostile()) == {
        "result": "Tool completed; output omitted."
    }


def test_repository_project_name_is_redacted_and_bounded() -> None:
    assert project_tool_result_for_provider(
        "analyze_repository", {"project_name": "velix-agent", "languages": ["Python"]}
    )["result"]["project_name"] == "velix-agent"
    for hostile in ("TOKEN=secret-value", "API_KEY=secret-value", "x" * 20_000):
        payload = project_tool_result_for_provider(
            "analyze_repository", {"project_name": hostile}
        )
        rendered = repr(payload)
        assert "secret-value" not in rendered
        assert len(rendered) < 16_000


def test_credential_family_prefix_suffix_redaction_uses_public_projection() -> None:
    cases = {
        "AWS_SECRET_ACCESS_KEY=secret-value": "secret-value",
        "x_AWS_SECRET_ACCESS_KEY_x=secret3": "secret3",
        "MY_API_KEY_VALUE=api-secret": "api-secret",
        "APP_CLIENT_SECRET_CONFIG=client-secret": "client-secret",
        "CUSTOM_ACCESS_TOKEN_FIELD=access-secret": "access-secret",
        "SERVICE_PASSWORD_BACKUP=password-secret": "password-secret",
    }
    for text, secret in cases.items():
        rendered = repr(project_tool_result_for_provider("run_command", {"stdout": text}))
        assert secret not in rendered
        assert "[REDACTED]" in rendered


def test_credential_redaction_handles_mixed_case_json_and_multiline_values() -> None:
    text = (
        'first=ok\n'
        'MiXeD_ApI_KeY_Field: "mixed-secret"\n'
        '{"nested": {"CUSTOM_ACCESS_TOKEN_FIELD": "nested-secret"}}\n'
        'ordinary output remains useful'
    )
    rendered = repr(project_tool_result_for_provider("run_command", {"stdout": text}))
    assert "mixed-secret" not in rendered
    assert "nested-secret" not in rendered
    assert "ordinary output remains useful" in rendered


def test_provider_safe_error_preserves_no_raw_diagnostics() -> None:
    """The public error contract is stable while internal details stay omitted."""
    payload = project_tool_result_for_provider(
        "read_file",
        {"content": "safe context"},
        error='open /private/work: password="do-not-leak"',
    )
    assert payload == {
        "error": "Tool execution failed. See internal diagnostics.",
        "details": {"failure_category": "tool_error"},
    }
    assert "do-not-leak" not in repr(payload)
    assert "safe context" not in repr(payload)


def test_malformed_quoted_credentials_fail_closed_through_projection() -> None:
    cases = [
        'PASSWORD "delimiter-secret',
        "PASSWORD 'delimiter-secret",
        'API_KEY "secret-value',
        'AWS_SECRET_ACCESS_KEY "secret-value',
        'PASSWORD="unterminated',
        "PASSWORD='unterminated",
        'API_KEY="secret value without closing quote',
        'AWS_SECRET_ACCESS_KEY="abc123',
        'x_PASSWORD_backup="secret',
        'mIxEd_CliEnT_sEcReT="mixed-secret',
        'prefix PASSWORD="bad\nordinary output after ambiguity',
        '{"nested": {"PASSWORD": "nested-secret}',
    ]
    for text in cases:
        payload = project_tool_result_for_provider("run_command", {"stdout": text})
        rendered = repr(payload)
        assert "unterminated" not in rendered
        assert "secret value without closing quote" not in rendered
        assert "abc123" not in rendered
        assert "mixed-secret" not in rendered
        assert "nested-secret" not in rendered
        assert "[REDACTED]" in rendered


def test_malformed_and_valid_assignments_never_leak_through_projection() -> None:
    text = 'PASSWORD="bad\nAPI_KEY="good-secret"\nordinary output remains'
    rendered = repr(project_tool_result_for_provider("run_command", {"stdout": text}))
    assert "bad" not in rendered
    assert "good-secret" not in rendered
    assert "ordinary output remains" not in rendered


def test_harmless_quoted_strings_and_output_remain_unchanged() -> None:
    text = 'message="hello world" ordinary output remains'
    payload = project_tool_result_for_provider("run_command", {"stdout": text})
    assert payload["result"]["stdout"] == text


def test_whitespace_delimited_credential_assignments_are_redacted() -> None:
    text = (
        "PASSWORD \"synthetic-password\" ordinary output\n"
        "api_key 'synthetic-api-key'\n"
        "prefix CLIENT_SECRET \"synthetic-client-secret\" suffix\n"
        "TOKEN=synthetic-token\n"
        "nested={PASSWORD \"synthetic-nested-password\"}\n"
        "ordinary output remains"
    )
    rendered = repr(project_tool_result_for_provider("run_command", {"stdout": text}))

    for secret in (
        "synthetic-password",
        "synthetic-api-key",
        "synthetic-client-secret",
        "synthetic-token",
        "synthetic-nested-password",
    ):
        assert secret not in rendered
    assert "ordinary output remains" in rendered


def test_unmatched_whitespace_delimited_credential_redacts_remaining_payload() -> None:
    text = (
        "prefix PASSWORD 'synthetic-unterminated\n"
        "API_KEY \"synthetic-following-secret\"\n"
        "nested={TOKEN 'synthetic-nested-secret'}"
    )
    rendered = repr(project_tool_result_for_provider("run_command", {"stdout": text}))

    assert "synthetic-unterminated" not in rendered
    assert "synthetic-following-secret" not in rendered
    assert "synthetic-nested-secret" not in rendered
    assert "[REDACTED]" in rendered
