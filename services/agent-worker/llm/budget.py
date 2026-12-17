from __future__ import annotations

import math

from llm.base import LLMRequest, LLMUsage
from llm.errors import BudgetExceededError


def estimate_input_tokens(request: LLMRequest) -> int:
    """Deterministically estimate input tokens from prompt character lengths."""
    total_chars = len(request.system_message) + len(request.user_message)
    return max(1, math.ceil(total_chars / 4))


class TaskTokenBudget:
    """Tracks cumulative token usage per task and per node against configured ceilings."""

    def __init__(
        self,
        task_budget: int,
        *,
        default_max_output_tokens: int = 2048,
        node_budgets: dict[str, int] | None = None,
    ) -> None:
        if task_budget <= 0:
            raise ValueError("task_budget must be positive")
        if default_max_output_tokens <= 0:
            raise ValueError("default_max_output_tokens must be positive")
        self._task_budget = task_budget
        self._default_max_output_tokens = default_max_output_tokens
        self._node_budgets: dict[str, int] = dict(node_budgets or {})
        self._used_by_task: dict[str, int] = {}
        self._used_by_task_node: dict[tuple[str, str], int] = {}

    @property
    def task_budget(self) -> int:
        return self._task_budget

    @property
    def node_budgets(self) -> dict[str, int]:
        return dict(self._node_budgets)

    def used_tokens(self, task_id: str) -> int:
        return self._used_by_task.get(task_id, 0)

    def node_used_tokens(self, task_id: str, node: str) -> int:
        return self._used_by_task_node.get((task_id, node), 0)

    def remaining_tokens(self, task_id: str) -> int:
        return max(0, self._task_budget - self.used_tokens(task_id))

    def estimate_request_tokens(
        self,
        request: LLMRequest,
        *,
        max_completion_tokens: int | None = None,
    ) -> tuple[int, int]:
        """Return (estimated_input_tokens, output_token_reservation)."""
        estimated_input = estimate_input_tokens(request)
        if max_completion_tokens is not None:
            output_reservation = max_completion_tokens
        elif request.max_output_tokens is not None:
            output_reservation = request.max_output_tokens
        else:
            output_reservation = self._default_max_output_tokens
        return estimated_input, output_reservation

    def check_available(
        self,
        request: LLMRequest,
        *,
        provider: str,
        model: str,
        max_completion_tokens: int | None = None,
    ) -> tuple[int, int]:
        """Validate remaining task and per-node budgets before invoking a provider."""
        estimated_input, output_reservation = self.estimate_request_tokens(
            request,
            max_completion_tokens=max_completion_tokens,
        )
        requested = estimated_input + output_reservation
        used = self.used_tokens(request.task_id)
        if used + requested > self._task_budget:
            raise BudgetExceededError(
                provider,
                model,
                task_id=request.task_id,
                used_tokens=used,
                requested_tokens=requested,
                budget=self._task_budget,
            )

        node_limit = self._node_budgets.get(request.node)
        if node_limit is not None:
            node_used = self.node_used_tokens(request.task_id, request.node)
            if node_used + requested > node_limit:
                raise BudgetExceededError(
                    provider,
                    model,
                    task_id=request.task_id,
                    used_tokens=node_used,
                    requested_tokens=requested,
                    budget=node_limit,
                    node=request.node,
                )

        return estimated_input, output_reservation

    def record_usage(
        self,
        task_id: str,
        usage: LLMUsage | None,
        *,
        fallback_tokens: int = 0,
        node: str | None = None,
    ) -> int:
        """Record actual tokens consumed by an attempt and return updated task total."""
        if usage is not None:
            actual = (
                usage.total_tokens
                if usage.total_tokens > 0
                else (usage.input_tokens + usage.output_tokens)
            )
        else:
            actual = max(0, fallback_tokens)
        updated = self.used_tokens(task_id) + actual
        self._used_by_task[task_id] = updated
        if node:
            key = (task_id, node)
            self._used_by_task_node[key] = self._used_by_task_node.get(key, 0) + actual
        return updated
