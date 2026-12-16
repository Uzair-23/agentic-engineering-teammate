from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel

_WORKER_ROOT = Path(__file__).resolve().parents[1]
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_WORKER_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKER_ROOT))

from core.config import load_worker_settings  # noqa: E402
from llm import InMemoryDailyQuotaStore, LLMRequest, create_router  # noqa: E402


class SmokeStatus(BaseModel):
    """Minimal structured output schema for the LLM Router smoke check."""

    status: str


async def _run_smoke() -> None:
    load_dotenv(_REPO_ROOT / ".env", override=False)
    settings = load_worker_settings()

    router = create_router(
        settings,
        daily_quota_store=InMemoryDailyQuotaStore(),
    )
    request = LLMRequest(
        task_id="smoke-task",
        run_id="smoke-run",
        node="smoke_test",
        system_message="Return ONLY valid JSON matching the requested schema.",
        user_message="reply with the word ok",
        response_schema=SmokeStatus,
        max_output_tokens=64,
        temperature=0.0,
        reasoning_effort="low",
    )

    response = await router.generate(request)
    print(f"provider/model: {response.provider}/{response.model}")
    print(f"parsed:         {response.parsed!r}")
    print(
        "usage:          "
        f"input={response.usage.input_tokens}, "
        f"output={response.usage.output_tokens}, "
        f"reasoning={response.usage.reasoning_tokens}, "
        f"total={response.usage.total_tokens}"
    )
    print(f"latency_ms:     {response.latency_ms:.2f}")


def main() -> None:
    """Run one minimal structured-output request through LLMRouter."""
    asyncio.run(_run_smoke())


if __name__ == "__main__":
    main()
