"""Agent Core for Phase 2."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from velix_agent.core.config import VelixConfig

from velix_agent.core.cancellation import CancellationContext
from velix_agent.core.logging import get_logger
from velix_agent.core.message import Message
from velix_agent.core.response import AgentResponse
from velix_agent.core.session import Session
from velix_agent.providers.base import Provider
from velix_agent.tools.base import ToolResult
from velix_agent.tools.registry import ToolRegistry

logger = get_logger("agent")


def _truncate_string(s: str, max_size: int, keep_end: bool = False) -> str:
    """Truncates a string if it exceeds max_size, leaving a marker."""
    if len(s) <= max_size:
        return s

    trunc_msg = "\n...[Output truncated due to size limit]...\n"
    actual_max = max_size - len(trunc_msg)
    if actual_max <= 0:
        return trunc_msg

    if keep_end:
        return trunc_msg + s[-actual_max:]
    else:
        return s[:actual_max] + trunc_msg


def _truncate_tool_result(res: ToolResult, max_size: int) -> ToolResult:
    """Safely limits the size of fields in a ToolResult."""
    import copy
    import json

    if res.status == "error" and res.error:
        truncated_error = _truncate_string(res.error, max_size, keep_end=True)
        return ToolResult(
            status=res.status, data=res.data, error=truncated_error, metadata=res.metadata
        )

    if res.data is None:
        return res

    if isinstance(res.data, str):
        truncated_data = _truncate_string(res.data, max_size, keep_end=False)
        if truncated_data is not res.data:
            return ToolResult(
                status=res.status, data=truncated_data, error=res.error, metadata=res.metadata
            )
        return res

    new_data = res.data
    changed = False

    if isinstance(res.data, dict):
        new_data = copy.deepcopy(res.data)
        # Leave a 256-byte allowance for JSON overhead so dict structure survives
        specific_max = max(0, max_size - 256)
        # Truncate specific known fields that can be large
        if (
            "content" in new_data
            and isinstance(new_data["content"], str)
            and len(new_data["content"]) > specific_max
        ):
            new_data["content"] = _truncate_string(
                new_data["content"], specific_max, keep_end=False
            )
            changed = True
        if (
            "stdout" in new_data
            and isinstance(new_data["stdout"], str)
            and len(new_data["stdout"]) > specific_max
        ):
            new_data["stdout"] = _truncate_string(new_data["stdout"], specific_max, keep_end=False)
            changed = True
        if (
            "stderr" in new_data
            and isinstance(new_data["stderr"], str)
            and len(new_data["stderr"]) > specific_max
        ):
            new_data["stderr"] = _truncate_string(new_data["stderr"], specific_max, keep_end=True)
            changed = True
    elif isinstance(res.data, list):
        new_data = copy.deepcopy(res.data)

    # Global serialized size protection
    try:
        serialized = json.dumps(new_data)
        if len(serialized) > max_size:
            # Fall back to a raw truncated string
            trunc_msg = "\n...[Output truncated due to size limit]...\n"
            actual_max = max_size - len(trunc_msg)
            final_data = trunc_msg if actual_max <= 0 else serialized[:actual_max] + trunc_msg

            return ToolResult(
                status=res.status, data=final_data, error=res.error, metadata=res.metadata
            )
    except Exception:
        # Fallback if json.dumps fails (e.g., non-serializable objects)
        pass

    if changed:
        return ToolResult(status=res.status, data=new_data, error=res.error, metadata=res.metadata)

    return res


class Agent:
    """The central Agent abstraction for VelixAgent.

    Responsible for processing user input, updating context, and returning responses.
    """

    def __init__(
        self,
        session: Session,
        provider: Provider | None = None,
        tool_registry: ToolRegistry | None = None,
        config: VelixConfig | None = None,
        memory_manager: Any | None = None,
    ) -> None:
        from velix_agent.core.config import VelixConfig

        self.session = session
        self._provider = provider
        self.tool_registry = tool_registry or ToolRegistry()
        self.config = config if config is not None else VelixConfig()
        self.memory_manager = memory_manager
        import os
        from pathlib import Path

        self.cwd = Path(os.getcwd())

    def _inject_project_memory(self, user_input: str, parts: list[Any]) -> None:
        """Inject historical project memory into the user's message parts."""
        if not self.config.enable_memory or not self.memory_manager:
            return

        try:
            from velix_agent.core.message import TextPart

            results = self.memory_manager.search(user_input, limit=3)
            facts = [r for r in results if r.get("memory_type") == "project_fact"][:3]

            if facts:
                memory_text = "<project_historical_memory>\n"
                for f in facts:
                    memory_text += f"- {f['topic']}: {f['content']}\n"
                memory_text += "</project_historical_memory>\n\n"

                # Ensure strictly bounded to 1000 characters
                if len(memory_text) > 1000:
                    memory_text = memory_text[:997] + "..."

                parts.insert(0, TextPart(text=memory_text))
        except Exception as e:
            logger.warning("Failed to inject passive memory: %s", e)

    def execute_turn(
        self,
        new_messages: list[Message],
        budget: Any = None,
        cancellation: CancellationContext | None = None,
    ) -> AgentResponse | None:
        """Execute one turn (LLM generation + tool execution).

        Returns AgentResponse if final, else None.
        """
        from velix_agent.core.message import Message, MessagePart, TextPart, ToolResultPart

        if not self._provider:
            return None
        if cancellation is not None and cancellation.is_cancelled():
            return AgentResponse(
                text="Execution cancelled.", status="error", error="Execution cancelled."
            )

        available_tools = self.tool_registry.list_tools()
        current_context = self.session.context.get_messages() + new_messages
        response = self._provider.generate(current_context, tools=available_tools)

        if response.status == "error" or not response.tool_calls:
            if response.status == "success":
                for msg in new_messages:
                    self.session.context.add_message(msg)
                if response.text:
                    self.session.context.add_assistant_message(response.text)
            return response

        assistant_parts: list[MessagePart] = []
        if response.text:
            assistant_parts.append(TextPart(text=response.text))

        for tc in response.tool_calls:
            assistant_parts.append(tc)
        new_messages.append(Message(role="assistant", content=assistant_parts))

        tool_results: list[MessagePart] = []

        from velix_agent.core.protections import RepeatedActionDetector

        for tc in response.tool_calls:
            start_time = time.perf_counter()

            if budget is not None:
                if budget.is_time_exceeded():
                    duration = time.perf_counter() - start_time
                    error_msg = "Global execution time limit exceeded."
                    logger.debug(
                        "Tool execution: name=%s id=%s status=error duration=%.3fs error=%r",
                        tc.tool_name,
                        tc.id,
                        duration,
                        error_msg,
                    )
                    tool_results.append(
                        ToolResultPart(
                            tool_name=tc.tool_name,
                            error=error_msg,
                            tool_call_id=tc.id,
                        )
                    )
                    continue

                if not budget.consume_tool():
                    duration = time.perf_counter() - start_time
                    error_msg = "Global tool invocation limit reached."
                    logger.debug(
                        "Tool execution: name=%s id=%s status=error duration=%.3fs error=%r",
                        tc.tool_name,
                        tc.id,
                        duration,
                        error_msg,
                    )
                    tool_results.append(
                        ToolResultPart(
                            tool_name=tc.tool_name,
                            error=error_msg,
                            tool_call_id=tc.id,
                        )
                    )
                    continue

            if RepeatedActionDetector.check_repeated_calls(new_messages, tc, limit=3):
                duration = time.perf_counter() - start_time
                error_msg = (
                    "Repeated tool call limit reached: identical action attempted too many times."
                )
                logger.debug(
                    "Tool execution: name=%s id=%s status=error duration=%.3fs error=%r",
                    tc.tool_name,
                    tc.id,
                    duration,
                    error_msg,
                )
                tool_results.append(
                    ToolResultPart(
                        tool_name=tc.tool_name,
                        error=error_msg,
                        tool_call_id=tc.id,
                    )
                )
                continue

            tool = self.tool_registry.get_tool(tc.tool_name)
            if tool is None:
                duration = time.perf_counter() - start_time
                logger.debug(
                    "Tool execution: name=%s id=%s status=error duration=%.3fs error=%r",
                    tc.tool_name,
                    tc.id,
                    duration,
                    "Unknown tool",
                )
                tool_results.append(
                    ToolResultPart(
                        tool_name=tc.tool_name,
                        error=f"Unknown tool: {tc.tool_name}",
                        tool_call_id=tc.id,
                    )
                )
                continue

            try:
                tool_args = dict(tc.args)
                if tc.tool_name == "run_command" and cancellation is not None:
                    tool_args["cancellation"] = cancellation
                res = tool.execute(**tool_args)
                duration = time.perf_counter() - start_time
                res = _truncate_tool_result(res, self.config.max_tool_output_size)

                if res.status == "error":
                    logger.debug(
                        "Tool execution: name=%s id=%s status=error "
                        "duration=%.3fs error=%r",
                        tc.tool_name,
                        tc.id,
                        duration,
                        res.error,
                    )
                    tool_results.append(
                        ToolResultPart(
                            tool_name=tc.tool_name,
                            data=res.data,
                            error=res.error,
                            tool_call_id=tc.id,
                            internal_metadata=dict(res.metadata),
                        )
                    )
                else:
                    logger.debug(
                        "Tool execution: name=%s id=%s status=success duration=%.3fs",
                        tc.tool_name,
                        tc.id,
                        duration,
                    )
                    tool_results.append(
                        ToolResultPart(
                            tool_name=tc.tool_name, data=res.data, tool_call_id=tc.id,
                            internal_metadata=dict(res.metadata),
                        )
                    )
            except TypeError as e:
                duration = time.perf_counter() - start_time
                error_msg = f"Invalid arguments: {e}"
                logger.debug(
                    "Tool execution: name=%s id=%s status=error duration=%.3fs error=%r",
                    tc.tool_name,
                    tc.id,
                    duration,
                    error_msg,
                )
                tool_results.append(
                    ToolResultPart(
                        tool_name=tc.tool_name,
                        error=error_msg,
                        tool_call_id=tc.id,
                    )
                )
            except Exception as e:
                duration = time.perf_counter() - start_time
                error_msg = f"Execution error: {e}"
                logger.debug(
                    "Tool execution: name=%s id=%s status=error duration=%.3fs error=%r",
                    tc.tool_name,
                    tc.id,
                    duration,
                    error_msg,
                )
                tool_results.append(
                    ToolResultPart(
                        tool_name=tc.tool_name,
                        error=error_msg,
                        tool_call_id=tc.id,
                    )
                )

        new_messages.append(Message(role="user", content=tool_results))
        return None

    def respond(self, user_input: str) -> AgentResponse:
        """Process a user message and generate a response."""
        logger.debug("Agent received input: %s", user_input)

        if not user_input.strip():
            return AgentResponse(
                text="Please provide a valid request.",
                status="error",
                error="Empty input received.",
            )

        # 1. Parse input with InputRouter
        from velix_agent.core.input_router import InputRouter

        parts = InputRouter.parse(
            user_input, max_size=self.config.max_input_file_size, cwd=self.cwd
        )

        # 2. Inject passive memory if enabled
        self._inject_project_memory(user_input, parts)

        # Guard against uninitialized provider
        if self._provider is None:
            return AgentResponse(
                text="Provider is not configured.",
                status="error",
                error="Provider was not initialized in Agent.",
            )

        try:
            from velix_agent.core.message import Message

            # We will accumulate messages generated in this turn
            new_messages: list[Message] = [Message(role="user", content=parts)]

            MAX_ITERATIONS = 5

            for _ in range(MAX_ITERATIONS):
                res = self.execute_turn(new_messages)
                if res is not None:
                    return res

            # Exceeded MAX_ITERATIONS
            return AgentResponse(
                text="Agent exceeded maximum tool iterations.",
                status="error",
                error="Max iterations reached.",
            )

        except Exception as e:
            # Autonomous shadow execution must let unexpected provider failures
            # reach its lifecycle owner so cleanup and failure reporting can run.
            if self.config is not None and self.config.use_shadow_workspace:
                raise
            from velix_agent.providers.errors import ProviderError

            if isinstance(e, ProviderError):
                logger.error(f"Provider Error: {e}")
                return AgentResponse(
                    text=str(e),
                    status="error",
                    error=str(e),
                )
            else:
                logger.exception("Agent response generation failed")
                return AgentResponse(
                    text="An unexpected error occurred while generating a response.",
                    status="error",
                    error=str(e),
                )
