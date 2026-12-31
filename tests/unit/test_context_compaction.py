"""Unit tests for conversation context size calculation and compaction."""

from velix_agent.core.compaction import (
    calculate_context_size,
    calculate_message_size,
    compact_context,
    needs_compaction,
)
from velix_agent.core.message import Message, TextPart, ToolCallPart, ToolResultPart


def test_calculate_message_and_context_size() -> None:
    m1 = Message(role="user", content="Hello world")
    assert calculate_message_size(m1) == 11

    m2 = Message(
        role="assistant",
        content=[
            TextPart(text="I will run tool"),
            ToolCallPart(id="call_1", tool_name="read_file", args={"path": "a.txt"}),
        ],
    )
    assert calculate_message_size(m2) > 20

    context = [m1, m2]
    expected_size = calculate_message_size(m1) + calculate_message_size(m2)
    assert calculate_context_size(context) == expected_size


def test_needs_compaction_threshold() -> None:
    short_context = [Message(role="user", content="short")]
    assert needs_compaction(short_context, max_chars=100) is False

    long_context = [Message(role="user", content="a" * 150)]
    assert needs_compaction(long_context, max_chars=100) is True


def test_compact_context_preserves_system_and_first_user_and_recent() -> None:
    system_msg = Message(role="system", content="You are a secure coding assistant.")
    task_msg = Message(role="user", content="Please refactor the calculator module.")

    middle_messages = []
    for i in range(10):
        # Heavy tool responses in the middle
        middle_messages.append(
            Message(
                role="assistant",
                content=[
                    TextPart(text=f"Thinking turn {i}"),
                    ToolCallPart(id=f"c_{i}", tool_name="read_file", args={"path": f"file_{i}.py"}),
                ],
            )
        )
        middle_messages.append(
            Message(
                role="user",
                content=[
                    ToolResultPart(
                        tool_name="read_file",
                        tool_call_id=f"c_{i}",
                        data={"content": "x" * 2000, "lines": 100},
                    )
                ],
            )
        )

    recent_msg1 = Message(role="user", content="Here is the latest failure in test_add.")
    recent_msg2 = Message(role="assistant", content="I will fix line 10 in calc.py.")

    full_conversation = [system_msg, task_msg, *middle_messages, recent_msg1, recent_msg2]

    # Full conversation is > 20,000 characters
    assert calculate_context_size(full_conversation) > 20_000

    # Compact to threshold 5,000 chars, preserving recent 2 turns
    compacted = compact_context(full_conversation, max_chars=5_000, preserve_recent=2)

    # 1. Size was reduced significantly
    assert calculate_context_size(compacted) < 5_000

    # 2. First message is still system message
    assert compacted[0].role == "system"
    assert isinstance(compacted[0].content[0], TextPart)
    assert compacted[0].content[0].text == "You are a secure coding assistant."

    # 3. Second message is still the original task message
    assert compacted[1].role == "user"
    assert isinstance(compacted[1].content[0], TextPart)
    assert compacted[1].content[0].text == "Please refactor the calculator module."

    # 4. Middle contains a summary block
    recap_found = any(
        any(isinstance(p, TextPart) and "[Context Compaction:" in p.text for p in m.content)
        for m in compacted
    )
    assert recap_found is True

    # 5. Recent 2 messages are preserved exactly
    recent_p1 = compacted[-2].content[0]
    recent_p2 = compacted[-1].content[0]
    assert isinstance(recent_p1, TextPart)
    assert recent_p1.text == "Here is the latest failure in test_add."
    assert isinstance(recent_p2, TextPart)
    assert recent_p2.text == "I will fix line 10 in calc.py."


def test_compact_context_preserves_error_evidence() -> None:
    system_msg = Message(role="system", content="System")
    task_msg = Message(role="user", content="Task")

    # A failed tool call in the middle
    failed_tool = Message(
        role="user",
        content=[
            ToolResultPart(
                tool_name="run_command",
                tool_call_id="call_fail",
                error="AssertionError: 4 != 5 in test_math.py:12",
            )
        ],
    )
    padding = [
        Message(role="assistant", content=f"Step {i} " + "a" * 1000) for i in range(8)
    ]
    recent = [Message(role="user", content="Now what?")]

    conv = [system_msg, task_msg, failed_tool, *padding, *recent]
    compacted = compact_context(conv, max_chars=2000, preserve_recent=1)

    # Provider-sensitive error text must not be mentioned in model context.
    summary_msg = next(m for m in compacted if "[Context Compaction:" in str(m.content))
    assert "AssertionError: 4 != 5" not in str(summary_msg.content)
    assert "Tool execution failed" in str(summary_msg.content)
