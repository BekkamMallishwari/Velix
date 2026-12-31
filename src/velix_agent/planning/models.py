"""Models for Task Planning."""

from dataclasses import dataclass, field
from enum import StrEnum


class StepStatus(StrEnum):
    PENDING = "PENDING"
    READY = "READY"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"


_LEGAL_STEP_TRANSITIONS: dict[StepStatus, set[StepStatus]] = {
    StepStatus.PENDING: {
        StepStatus.READY, StepStatus.IN_PROGRESS, StepStatus.BLOCKED, StepStatus.CANCELLED
    },
    StepStatus.READY: {StepStatus.IN_PROGRESS, StepStatus.CANCELLED},
    StepStatus.IN_PROGRESS: {
        StepStatus.READY, StepStatus.COMPLETED, StepStatus.FAILED,
        StepStatus.BLOCKED, StepStatus.CANCELLED,
    },
    StepStatus.COMPLETED: set(),
    StepStatus.FAILED: {StepStatus.READY, StepStatus.CANCELLED},
    StepStatus.BLOCKED: {StepStatus.CANCELLED},
    StepStatus.CANCELLED: set(),
}


@dataclass
class TaskStep:
    step_id: str
    title: str
    description: str
    dependencies: list[str] = field(default_factory=list)
    success_criteria: list[str] = field(default_factory=list)
    failure_criteria: list[str] = field(default_factory=list)
    required_capabilities: list[str] = field(default_factory=list)
    context: str = ""
    retry_context: str = ""
    status: StepStatus = StepStatus.PENDING
    expected_outcomes: list[str] = field(default_factory=list)
    relevant_files: list[str] = field(default_factory=list)
    relevant_directories: list[str] = field(default_factory=list)
    verification_steps: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    preconditions: list[str] = field(default_factory=list)

    def transition_to(self, status: StepStatus) -> None:
        """Apply a legal lifecycle transition for this step."""
        if status == self.status:
            return
        if status not in _LEGAL_STEP_TRANSITIONS[self.status]:
            raise ValueError(f"Invalid task-step transition: {self.status} -> {status}")
        self.status = status

    def __post_init__(self) -> None:
        if not self.step_id or len(self.step_id) > 50:
            raise ValueError("step_id must be 1-50 characters")
        if not self.title or len(self.title) > 200:
            raise ValueError("title must be 1-200 characters")
        if len(self.description) > 2000:
            raise ValueError("description exceeds 2000 characters")
        if len(self.context) > 2000:
            raise ValueError("context exceeds 2000 characters")
        if len(self.retry_context) > 8000:
            raise ValueError("retry_context exceeds 8000 characters")
        if len(self.dependencies) > 20:
            raise ValueError("Too many dependencies")
        if len(self.success_criteria) > 10:
            raise ValueError("Too many success_criteria")
        if len(self.failure_criteria) > 10:
            raise ValueError("Too many failure_criteria")
        for name, values, limit in (
            ("expected_outcomes", self.expected_outcomes, 10),
            ("relevant_files", self.relevant_files, 20),
            ("relevant_directories", self.relevant_directories, 20),
            ("verification_steps", self.verification_steps, 10),
            ("risks", self.risks, 10),
            ("preconditions", self.preconditions, 10),
        ):
            if len(values) > limit:
                raise ValueError(f"Too many {name}")
            if not all(isinstance(value, str) and value.strip() for value in values):
                raise ValueError(f"{name} must contain non-empty strings")
            if any(len(value) > 500 for value in values):
                raise ValueError(f"{name} contains an item exceeding 500 characters")


@dataclass
class TaskPlan:
    goal: str
    steps: list[TaskStep] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    repository_context: dict[str, object] = field(default_factory=dict)
    risks: list[str] = field(default_factory=list)
    verification_strategy: list[str] = field(default_factory=list)

    def validate(self) -> None:
        if not self.goal or len(self.goal) > 1000:
            raise ValueError("goal must be 1-1000 characters")
        if not self.steps:
            raise ValueError("TaskPlan must have at least one step")
        if len(self.steps) > 20:
            raise ValueError("TaskPlan exceeds maximum 20 steps")
        if len(self.constraints) > 20:
            raise ValueError("Too many constraints")
        if len(self.assumptions) > 20:
            raise ValueError("Too many assumptions")
        if len(self.repository_context) > 20:
            raise ValueError("Too much repository_context")
        for name, values, limit in (
            ("risks", self.risks, 20),
            ("verification_strategy", self.verification_strategy, 10),
        ):
            if len(values) > limit:
                raise ValueError(f"Too many {name}")
            if not all(isinstance(value, str) and value.strip() for value in values):
                raise ValueError(f"{name} must contain non-empty strings")

        step_ids = set()
        for step in self.steps:
            if step.step_id in step_ids:
                raise ValueError(f"Duplicate step ID: {step.step_id}")
            step_ids.add(step.step_id)
            if step.step_id in step.dependencies:
                raise ValueError(f"Self dependency found in step: {step.step_id}")

        for step in self.steps:
            for dep in step.dependencies:
                if dep not in step_ids:
                    raise ValueError(f"Invalid dependency '{dep}' in step '{step.step_id}'")

        # Check for circular dependencies using DFS
        visited: dict[str, int] = {}
        step_dict = {step.step_id: step for step in self.steps}

        def dfs(node_id: str) -> None:
            if visited.get(node_id) == 0:
                raise ValueError("Circular dependency detected")
            if visited.get(node_id) == 1:
                return

            visited[node_id] = 0
            for dep in step_dict[node_id].dependencies:
                dfs(dep)
            visited[node_id] = 1

        for step in self.steps:
            if step.step_id not in visited:
                dfs(step.step_id)
