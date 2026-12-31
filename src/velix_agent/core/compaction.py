"""Context compaction and token budgeting for multi-turn agent execution."""

from __future__ import annotations

import json

from velix_agent.core.logging import get_logger
from velix_agent.core.message import Message, TextPart, ToolCallPart, ToolResultPart
from velix_agent.providers.serialization import normalize_provider_value, provider_safe_error

logger = get_logger("core.compaction")

DEFAULT_MAX_CONTEXT_CHARS = 32_000
DEFAULT_PRESERVE_RECENT_TURNS = 4


def calculate_message_size(message: Message) -> int:
    """Calculate the approximate character size of a Message."""
    if isinstance(message.content, str):
        return len(message.content)
    if isinstance(message.content, list):
        total = 0
        for part in message.content:
            if isinstance(part, TextPart):
                total += len(part.text)
            elif isinstance(part, ToolCallPart):
                total += len(part.tool_name) + len(json.dumps(part.args))
            elif isinstance(part, ToolResultPart):
                if part.error:
                    total += len(provider_safe_error(part.error))
                if part.data is not None:
                    total += len(json.dumps(normalize_provider_value(part.data), allow_nan=False))
            elif hasattr(part, "text"):
                total += len(getattr(part, "text", ""))
        return total
    return len(json.dumps(normalize_provider_value(message.content), allow_nan=False))


def calculate_context_size(messages: list[Message]) -> int:
    """Calculate total character count across all messages in a conversation context."""
    return sum(calculate_message_size(m) for m in messages)


def needs_compaction(messages: list[Message], max_chars: int = DEFAULT_MAX_CONTEXT_CHARS) -> bool:
    """Check if the conversation context exceeds the character threshold."""
    return calculate_context_size(messages) > max_chars


def _summarize_tool_result(part: ToolResultPart) -> str:
    """Summarize a single ToolResultPart to retain essential outcome."""
    if part.error:
        # Keep the error message since it explains what failed
        return f"[Tool '{part.tool_name}' failed: {provider_safe_error(part.error)}]"

    if isinstance(part.data, dict):
        if "exit_code" in part.data:
            ec = part.data.get("exit_code")
            summary = f"[Tool '{part.tool_name}' exited with code {ec}]"
            # If stderr had error markers, preserve brief notice
            return summary
        if "content" in part.data:
            return f"[Tool '{part.tool_name}' read file content]"

    return f"[Tool '{part.tool_name}' succeeded]"


def compact_context(
    messages: list[Message],
    max_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
    preserve_recent: int = DEFAULT_PRESERVE_RECENT_TURNS,
) -> list[Message]:
    """Compact older turns in context while preserving instructions and recent evidence.

    Preserves:
    1. System messages (system prompt & security constraints)
    2. Initial user instructions / original coding task
    3. The most recent `preserve_recent` messages verbatim
    4. Key failure evidence and error snippets

    Replaces verbose middle tool executions with concise action summaries.
    """
    if len(messages) <= preserve_recent + 2 or not needs_compaction(messages, max_chars):
        return list(messages)

    logger.info(
        "Compacting conversation context (current size: %d chars, target: %d)",
        calculate_context_size(messages),
        max_chars,
    )

    # Separate system messages, initial task, middle turns, and recent turns
    system_messages: list[Message] = []
    first_user_message: Message | None = None
    middle_messages: list[Message] = []
    recent_messages = messages[-preserve_recent:]

    eligible_for_compaction = messages[:-preserve_recent]

    for m in eligible_for_compaction:
        if m.role == "system":
            system_messages.append(m)
        elif first_user_message is None and m.role == "user":
            first_user_message = m
        else:
            middle_messages.append(m)

    # Summarize middle messages
    action_summaries: list[str] = []
    for m in middle_messages:
        if m.role == "assistant":
            if isinstance(m.content, list):
                for part in m.content:
                    if isinstance(part, TextPart) and part.text.strip():
                        # Keep brief rationale
                        first_line = part.text.strip().splitlines()[0][:120]
                        action_summaries.append(f"Agent decided: {first_line}")
                    elif isinstance(part, ToolCallPart):
                        action_summaries.append(f"Agent called tool '{part.tool_name}'")
            elif isinstance(m.content, str) and m.content.strip():
                first_line = m.content.strip().splitlines()[0][:120]
                action_summaries.append(f"Agent: {first_line}")
        elif m.role == "user" and isinstance(m.content, list):
            for part in m.content:
                if isinstance(part, ToolResultPart):
                    action_summaries.append(_summarize_tool_result(part))

    # Build compacted recap message
    recap_text = (
        "[Context Compaction: Summary of earlier actions]\n"
        + "\n".join(f"- {s}" for s in action_summaries[-15:])  # Keep up to 15 key summaries
        + "\n[End of earlier actions summary]"
    )
    compacted_middle = [Message(role="system", content=recap_text)]

    result: list[Message] = []
    result.extend(system_messages)
    if first_user_message is not None:
        result.append(first_user_message)
    result.extend(compacted_middle)
    result.extend(recent_messages)

    logger.info("Context compacted to %d chars", calculate_context_size(result))
    return result
