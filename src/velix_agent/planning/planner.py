"""Task Planner implementation."""

import json
import re
from copy import deepcopy
from typing import Any

from velix_agent.core.message import Message, TextPart
from velix_agent.memory.store import MemoryManager
from velix_agent.planning.models import TaskPlan, TaskStep
from velix_agent.providers.base import Provider
from velix_agent.providers.serialization import (
    provider_safe_planning_context,
    provider_safe_retry_context,
)
from velix_agent.repository import RepositoryAnalyzer
from velix_agent.workspace.models import WorkspaceContext


class PlanningError(Exception):
    """Base exception for planning errors."""

    pass


class InvalidPlanError(PlanningError):
    """Raised when the generated plan is invalid or malformed."""

    pass


class CapabilityUnavailableError(PlanningError):
    """Raised when a required capability is explicitly unavailable."""

    pass


class ReplanningUnavailableError(PlanningError):
    """Raised when execution ownership prevents safe replanning."""

    pass


class TaskPlanner:
    """Generates execution plans from user requests without executing them."""

    def __init__(
        self,
        provider: Provider,
        memory_manager: MemoryManager | None = None,
        runtime_manager: Any | None = None,
        sandbox_manager: Any | None = None,
        workspace_context: WorkspaceContext | None = None,
    ) -> None:
        self.provider = provider
        self.memory_manager = memory_manager
        self.runtime_manager = runtime_manager
        self.sandbox_manager = sandbox_manager
        self.workspace_context = workspace_context

    def _repository_context(self, user_request: str) -> dict[str, object]:
        """Return a bounded, read-only repository summary for planning."""
        if self.workspace_context is None:
            return {}
        try:
            active_root = self.workspace_context.require_active()
            summary = RepositoryAnalyzer(active_root, max_files=2000).analyze()
        except (OSError, RuntimeError, ValueError):
            return {}

        terms = {
            term.lower()
            for term in re.findall(r"[A-Za-z0-9_./-]+", user_request)
            if len(term) > 2
        }
        candidates = (
            summary.changed_files
            + summary.configuration_files
            + summary.entry_points
            + summary.test_locations
            + summary.relevant_files
            + summary.file_structure
        )
        selected: list[str] = []
        for path in candidates:
            normalized = path.lower()
            if path not in selected and (
                path in summary.changed_files
                or any(term in normalized for term in terms)
            ):
                selected.append(path)
        selected.extend(
            path for path in candidates
            if path not in selected
            and path in (
                summary.configuration_files
                + summary.entry_points
                + summary.test_locations
            )
        )
        return {
            "project_name": summary.project_name,
            "languages": summary.languages[:10],
            "frameworks": summary.frameworks[:10],
            "package_manager": summary.package_manager,
            "dependencies": {
                name: values[:30] for name, values in list(summary.dependencies.items())[:5]
            },
            "changed_files": summary.changed_files[:30],
            "relevant_paths": selected[:40],
            "configuration_files": summary.configuration_files[:20],
            "test_locations": summary.test_locations[:20],
            "note": "Repository summary is bounded and may be incomplete.",
        }

    def _build_context_prompt(self, user_request: str) -> str:
        prompt = "Create an execution plan for the following request.\n\n"
        prompt += f"USER REQUEST:\n{user_request}\n\n"

        repository_context = self._repository_context(user_request)
        if repository_context:
            safe_context = provider_safe_planning_context(repository_context)
            serialized = json.dumps(safe_context, sort_keys=True)
            prompt += f"<repository_context>\n{serialized[:6000]}\n</repository_context>\n\n"

        if self.memory_manager:
            try:
                results = self.memory_manager.search(user_request, limit=3)
                facts = [r for r in results if r.get("memory_type") == "project_fact"]
                if facts:
                    prompt += "<project_historical_memory>\n"
                    for f in facts:
                        prompt += f"- {f['topic']}: {f['content']}\n"
                    prompt += "</project_historical_memory>\n\n"
            except Exception:
                pass  # Ignore memory failures for planning

        prompt += "<sandbox_capabilities>\n"
        if self.sandbox_manager:
            caps = self.sandbox_manager.get_capabilities()
            for name, status in caps.as_dict().items():
                prompt += f"{name}: {status.value}\n"
        else:
            prompt += "Unknown\n"
        prompt += "</sandbox_capabilities>\n\n"

        prompt += "<runtime_capabilities>\n"
        if self.runtime_manager:
            if self.workspace_context is None:
                raise PlanningError("Active workspace context is required for runtime detection")
            runtimes = self.runtime_manager.detect_all(
                workspace_root=self.workspace_context.require_active()
            )
            for name, info in runtimes.items():
                if info.status.value == "SUPPORTED":
                    prompt += f"{name}: available (v{info.version})\n"
                else:
                    prompt += f"{name}: {info.status.value}\n"
        else:
            prompt += "Unknown\n"
        prompt += "</runtime_capabilities>\n\n"

        prompt += (
            "Respond strictly with a JSON object representing the plan.\n"
            "Format:\n"
            "{\n"
            '    "goal": "string (max 1000 chars)",\n'
            '    "steps": [\n'
            "        {\n"
            '            "step_id": "string",\n'
            '            "title": "string (max 200 chars)",\n'
            '            "description": "string (max 2000 chars)",\n'
            '            "dependencies": ["step_id1"],\n'
            '            "success_criteria": ["string"],\n'
            '            "failure_criteria": ["string"],\n'
            '            "required_capabilities": ["string"],\n'
            '            "context": "string",\n'
            '            "expected_outcomes": ["string"],\n'
            '            "relevant_files": ["workspace-relative/path"],\n'
            '            "relevant_directories": ["workspace-relative/path"],\n'
            '            "verification_steps": ["string"],\n'
            '            "risks": ["string"],\n'
            '            "preconditions": ["string"]\n'
            "        }\n"
            "    ],\n"
            '    "constraints": ["string"],\n'
            '    "assumptions": ["string"],\n'
            '    "repository_context": {},\n'
            '    "risks": ["string"],\n'
            '    "verification_strategy": ["string"]\n'
            "}\n"
        )
        return prompt

    def create_plan(self, user_request: str) -> TaskPlan:
        """Create a plan from a user request."""
        if not user_request.strip():
            raise InvalidPlanError("Empty request cannot be planned.")

        prompt = self._build_context_prompt(user_request)

        msg = Message(role="user", content=[TextPart(text=prompt)])
        response = self.provider.generate([msg], tools=[])

        if response.status == "error":
            raise PlanningError(f"Provider failed: {response.error}")

        text = response.text or ""

        parsed = None
        match = re.search(r"```json\s*(.*?)\s*```", text, re.DOTALL)
        try:
            parsed = json.loads(match.group(1)) if match else json.loads(text)
        except json.JSONDecodeError as e:
            raise InvalidPlanError("Failed to parse JSON plan from provider output.") from e

        if not isinstance(parsed, dict):
            raise InvalidPlanError("Plan must be a JSON object.")

        try:
            raw_steps = parsed.get("steps", [])
            if not isinstance(raw_steps, list):
                raise InvalidPlanError("Plan steps must be a list.")
            self._require_string(parsed, "goal")
            for field_name in ("constraints", "assumptions", "risks", "verification_strategy"):
                self._require_string_list(parsed, field_name)
            repository_context = parsed.get("repository_context", {})
            if not isinstance(repository_context, dict):
                raise InvalidPlanError("repository_context must be an object.")

            steps = []
            for s in raw_steps:
                if not isinstance(s, dict):
                    raise InvalidPlanError("Each plan step must be an object.")
                for field_name in (
                    "step_id", "title", "description", "context", "retry_context"
                ):
                    if field_name in s and not isinstance(s[field_name], str):
                        raise InvalidPlanError(f"Step field '{field_name}' must be a string.")
                for field_name in (
                    "dependencies", "success_criteria", "failure_criteria",
                    "required_capabilities", "expected_outcomes", "relevant_files",
                    "relevant_directories", "verification_steps", "risks", "preconditions",
                ):
                    self._require_string_list(s, field_name)
                step = TaskStep(
                    step_id=s.get("step_id", ""),
                    title=s.get("title", ""),
                    description=s.get("description", ""),
                    dependencies=s.get("dependencies", []),
                    success_criteria=s.get("success_criteria", []),
                    failure_criteria=s.get("failure_criteria", []),
                    required_capabilities=s.get("required_capabilities", []),
                    context=s.get("context", ""),
                    expected_outcomes=s.get("expected_outcomes", []),
                    relevant_files=s.get("relevant_files", []),
                    relevant_directories=s.get("relevant_directories", []),
                    verification_steps=s.get("verification_steps", []),
                    risks=s.get("risks", []),
                    preconditions=s.get("preconditions", []),
                )
                self._validate_references(step)
                steps.append(step)

            plan = TaskPlan(
                goal=parsed.get("goal", ""),
                steps=steps,
                constraints=parsed.get("constraints", []),
                assumptions=parsed.get("assumptions", []),
                repository_context=(
                    parsed.get("repository_context", {})
                    if isinstance(parsed.get("repository_context", {}), dict)
                    else {}
                ),
                risks=parsed.get("risks", []),
                verification_strategy=parsed.get("verification_strategy", []),
            )
            plan.validate()
            return plan
        except ValueError as e:
            raise InvalidPlanError(f"Plan validation failed: {e}") from e

    def replan(
        self,
        plan: TaskPlan,
        failed_step_id: str,
        failure_context: str,
        cancellation_context: Any | None = None,
    ) -> TaskPlan:
        """Create a revised plan while preserving completed steps.

        This is an explicit boundary for callers; ordinary retry handling stays
        in the orchestrator.  The planner never executes the returned plan.
        """
        if cancellation_context is not None and (
            getattr(cancellation_context, "has_active_execution", False)
            and not getattr(cancellation_context, "termination_confirmed", False)
        ):
            raise ReplanningUnavailableError(
                "Cannot replan while execution termination is unconfirmed."
            )
        completed = [step for step in plan.steps if step.status.value == "COMPLETED"]
        if failed_step_id not in {step.step_id for step in plan.steps}:
            raise PlanningError(f"Unknown failed step: {failed_step_id}")
        request = (
            f"Replan the remaining work for goal: {plan.goal}\n"
            f"Completed step IDs (do not repeat): {[step.step_id for step in completed]}\n"
            f"Failed step ID: {failed_step_id}\n"
            "Failure context: Review the failed attempt and propose safe remaining work.\n"
            f"Failure signal: {provider_safe_retry_context(failure_context)}"
        )
        revised = self.create_plan(request)
        completed_ids = {step.step_id for step in completed}
        revised.steps = [
            *deepcopy(completed),
            *[step for step in revised.steps if step.step_id not in completed_ids],
        ]
        revised.validate()
        return revised

    @staticmethod
    def _require_string(value: dict[str, object], name: str) -> None:
        if name in value and not isinstance(value[name], str):
            raise InvalidPlanError(f"{name} must be a string.")

    @staticmethod
    def _require_string_list(value: dict[str, object], name: str) -> None:
        item = value.get(name, [])
        if not isinstance(item, list) or not all(isinstance(entry, str) for entry in item):
            raise InvalidPlanError(f"{name} must be a list of strings.")

    def _validate_references(self, step: TaskStep) -> None:
        if self.workspace_context is None:
            if step.relevant_files or step.relevant_directories:
                raise InvalidPlanError(
                    "File and directory references require an active workspace."
                )
            return
        root = self.workspace_context.require_active()
        from velix_agent.utils.paths import resolve_safe_path

        for reference in (*step.relevant_files, *step.relevant_directories):
            reference_path = reference.replace("\\", "/")
            filename = reference_path.rsplit("/", 1)[-1].lower()
            if (
                filename.startswith(".env")
                or "secret" in filename
                or "credential" in filename
                or filename.endswith((".pem", ".key", ".p12", ".pfx"))
            ):
                raise InvalidPlanError(f"Sensitive workspace reference: {reference}")
            try:
                resolved = resolve_safe_path(root, reference)
            except (OSError, PermissionError, ValueError) as exc:
                raise InvalidPlanError(f"Invalid workspace reference: {reference}") from exc
            if resolved == root / ".git" or ".git" in resolved.relative_to(root).parts:
                raise InvalidPlanError(f"Protected workspace reference: {reference}")
