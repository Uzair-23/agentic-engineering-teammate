from __future__ import annotations

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

ReasoningEffort = Literal["low", "medium", "high"]


class LLMUsage(BaseModel):
    """Token accounting metadata for a single model call."""

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(ge=0)


class LLMRequest(BaseModel):
    """Provider-neutral model request payload."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    task_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    node: str = Field(min_length=1)
    system_message: str = Field(min_length=1)
    user_message: str = Field(min_length=1)
    response_schema: type[BaseModel] | None = None
    max_output_tokens: int | None = Field(default=None, gt=0)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    reasoning_effort: ReasoningEffort = "medium"


class LLMResponse(BaseModel):
    """Provider-neutral model response payload."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    text: str
    parsed: BaseModel | None = None
    usage: LLMUsage
    latency_ms: float = Field(ge=0.0)
    provider: str
    model: str
    finish_reason: str | None = None
    rate_limit_headers: dict[str, str] = Field(default_factory=dict)


class LLMProvider(Protocol):
    """Provider adapter contract consumed by the LLM Router."""

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Execute a single bounded model generation call."""
        ...
