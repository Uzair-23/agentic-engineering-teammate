from __future__ import annotations

import math
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import UUID

from app.models import AgentEvent, Approval, Artifact, Task, TaskRun, TaskStatus
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, interrupt
from shared_schemas import (
    CodeEvidence,
    ImplementationPlan,
    InvestigationFact,
    InvestigationHypothesis,
    InvestigationReport,
    InvestigationRunMetadata,
    PlanArtifactMetadata,
    RelevantFile,
    compute_plan_hash,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from graphs.coding import build_coding_nodes
from graphs.publish import build_final_review_node, run_publish_sequence
from graphs.testing import build_testing_nodes
from graphs.verification import build_verification_nodes
from llm.base import LLMRequest
from llm.errors import BudgetExceededError
from policies.plan_validation import validate_plan_against_repo
from prompts.investigation import (
    PROMPT_VERSION,
    IssueUnderstandingOutput,
    LLMInvestigationDraft,
    build_investigate_prompts,
    build_understand_issue_prompts,
    estimate_chars_tokens,
)
from prompts.planning import build_trimmed_create_plan_prompts
from state.investigation import InvestigationState
from tools import (
    FindSymbolsInput,
    FindTestsForFileInput,
    GetRepositoryMetadataInput,
    ListRepositoryFilesInput,
    ReadFileInput,
    RepositoryToolCache,
    SearchCodeInput,
    ToolSecurityError,
    ToolTimeoutError,
    find_symbols,
    find_tests_for_file,
    get_repository_metadata,
    list_repository_files,
    read_file,
    search_code,
    validate_repo_path,
)

if TYPE_CHECKING:
    from worker.runner import PipelineResult, WorkerExecutionContext

MAX_LLM_CALLS_PER_RUN = 3
EVIDENCE_TOKEN_TARGET = 3500
_MAX_DISCOVERED_FILES = 12
_MAX_SEARCH_HINTS = 12
_SNIPPET_CONTEXT_BEFORE = 15
_SNIPPET_CONTEXT_AFTER = 25
_IDENT_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


async def _save_artifact(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: UUID,
    artifact_type: str,
    name: str,
    metadata: dict[str, Any],
) -> UUID:
    artifact_id = uuid.uuid4()
    async with session_factory() as session:
        artifact = Artifact(
            id=artifact_id,
            run_id=run_id,
            artifact_type=artifact_type,
            storage_key=f"db://task-runs/{run_id}/{name}_{artifact_id}.json",
            artifact_metadata=metadata,
        )
        session.add(artifact)
        await session.commit()
    return artifact_id


async def _load_artifact(
    session_factory: async_sessionmaker[AsyncSession],
    artifact_id: str,
) -> dict[str, Any]:
    target_id = UUID(artifact_id)
    async with session_factory() as session:
        artifact = (
            await session.execute(select(Artifact).where(Artifact.id == target_id))
        ).scalar_one_or_none()
    if artifact is None:
        raise RuntimeError(f"Artifact {artifact_id} not found")
    return dict(artifact.artifact_metadata)


async def _find_issue_snapshot_artifact_id(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: UUID,
) -> str | None:
    async with session_factory() as session:
        artifact = (
            await session.execute(
                select(Artifact)
                .where(Artifact.run_id == run_id, Artifact.artifact_type == "issue_snapshot")
                .order_by(Artifact.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    return str(artifact.id) if artifact is not None else None


async def _run_tracked_tool[T](
    ctx: WorkerExecutionContext,
    *,
    tool_name: str,
    input_summary: dict[str, Any],
    fn: Callable[[], T],
) -> T:
    started = time.perf_counter()
    try:
        result = fn()
        duration_ms = int((time.perf_counter() - started) * 1000)
        summary = dict(input_summary)
        if hasattr(result, "cache_hit"):
            summary["cache_hit"] = bool(result.cache_hit)
        await ctx.audit.record_tool_execution(
            ctx.run_id,
            tool_name=tool_name,
            input_summary=summary,
            status="succeeded",
            duration_ms=duration_ms,
        )
        return result
    except Exception:
        duration_ms = int((time.perf_counter() - started) * 1000)
        await ctx.audit.record_tool_execution(
            ctx.run_id,
            tool_name=tool_name,
            input_summary=input_summary,
            status="failed",
            duration_ms=duration_ms,
        )
        raise


def _normalize_lines(text: str) -> list[str]:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _snippet_matches_actual(cited_snippet: str, actual_content: str) -> bool:
    cited_lines = _normalize_lines(cited_snippet)
    actual_lines = _normalize_lines(actual_content)
    if not cited_lines or not actual_lines:
        return False
    if cited_lines == actual_lines:
        return True
    # Allow a contiguous line-exact subslice within the cited line window.
    window = len(cited_lines)
    if window > len(actual_lines):
        return False
    return any(
        actual_lines[i : i + window] == cited_lines for i in range(len(actual_lines) - window + 1)
    )


def _trim_evidence_to_budget(
    understanding: IssueUnderstandingOutput,
    candidates: list[dict[str, Any]],
    *,
    max_request_tokens: int,
    max_completion_tokens: int,
    evidence_target_tokens: int = EVIDENCE_TOKEN_TARGET,
) -> list[dict[str, Any]]:
    """Deterministically rank-trim evidence snippets so Call 2/3 never exceeds request cap."""
    base_sys, base_usr = build_investigate_prompts(understanding, [])
    base_tokens = estimate_chars_tokens(base_sys, base_usr)
    available_for_request = max(0, max_request_tokens - max_completion_tokens - base_tokens - 64)
    budget_tokens = min(evidence_target_tokens, available_for_request)

    selected: list[dict[str, Any]] = []
    used_tokens = 0

    for idx, item in enumerate(candidates, start=1):
        content = str(item.get("snippet") or "")
        if not content.strip():
            continue
        snippet_entry: dict[str, Any] = {
            "id": f"ev-{idx}",
            "path": str(item["path"]),
            "start_line": int(item["start_line"]),
            "end_line": int(item["end_line"]),
            "snippet": content,
            "reason": str(item.get("reason") or ""),
        }
        est = max(1, math.ceil(len(content) / 4)) + 24

        if used_tokens + est <= budget_tokens:
            selected.append(snippet_entry)
            used_tokens += est
            continue

        remaining = budget_tokens - used_tokens - 24
        if remaining >= 40:
            lines = content.splitlines(keepends=True)
            kept_lines: list[str] = []
            kept_chars = 0
            max_chars = remaining * 4
            for line in lines:
                if kept_chars + len(line) > max_chars:
                    break
                kept_lines.append(line)
                kept_chars += len(line)
            if len(kept_lines) >= 3:
                trimmed_content = "".join(kept_lines)
                snippet_entry["snippet"] = trimmed_content
                snippet_entry["end_line"] = snippet_entry["start_line"] + len(kept_lines) - 1
                selected.append(snippet_entry)
                used_tokens += max(1, math.ceil(len(trimmed_content) / 4)) + 24
        break

    # Final hard verification against actual prompt builder.
    while selected:
        sys_msg, usr_msg = build_investigate_prompts(understanding, selected)
        if estimate_chars_tokens(sys_msg, usr_msg) + max_completion_tokens <= max_request_tokens:
            break
        selected.pop()

    return selected


def build_investigation_graph(
    ctx: WorkerExecutionContext,
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    tool_cache: RepositoryToolCache | None = None,
    on_before_node: Callable[[str], Awaitable[None]] | None = None,
    stop_after_investigation: bool = False,
    include_coding: bool = True,
    include_testing: bool = True,
    include_verification: bool = True,
    include_publish: bool = True,
) -> CompiledStateGraph[InvestigationState, Any, Any, Any]:
    """Compile the Phase 3/4/5 LangGraph investigation, planning, and coding workflow."""
    cache = tool_cache if tool_cache is not None else RepositoryToolCache()

    async def _enter_node(node_name: str, state: InvestigationState) -> None:
        ctx.current_stage = node_name
        await ctx.check_cancelled(node_name)
        if on_before_node is not None:
            await on_before_node(node_name)
        await ctx.audit.record_node_transition(
            ctx.run_id,
            node=node_name,
            from_stage=state.get("current_stage"),
            to_stage=node_name,
            status=TaskStatus.ANALYZING.value,
        )

    async def understand_issue_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("understand_issue", state)
        llm_calls = int(state.get("llm_calls", 0))
        if llm_calls >= MAX_LLM_CALLS_PER_RUN:
            raise RuntimeError("Exceeded maximum LLM calls per run")

        snapshot = await _load_artifact(ctx.session_factory, state["issue_snapshot_artifact_id"])
        sys_msg, usr_msg = build_understand_issue_prompts(snapshot)

        try:
            response = await ctx.router.generate(
                LLMRequest(
                    task_id=str(ctx.task_id),
                    run_id=str(ctx.run_id),
                    node="understand_issue",
                    system_message=sys_msg,
                    user_message=usr_msg,
                    response_schema=IssueUnderstandingOutput,
                    max_output_tokens=min(
                        ctx.settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS,
                        1000,
                    ),
                    temperature=0.0,
                    reasoning_effort="low",
                )
            )
        except BudgetExceededError as exc:
            raise _budget_exhausted_error("understand_issue") from exc

        assert isinstance(response.parsed, IssueUnderstandingOutput)
        understanding = response.parsed
        art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="issue_understanding",
            name="issue_understanding",
            metadata=understanding.model_dump(mode="json"),
        )
        return {
            "issue_understanding_artifact_id": str(art_id),
            "needs_clarification_early": understanding.needs_clarification,
            "out_of_scope_early": understanding.out_of_scope,
            "llm_calls": llm_calls + 1,
            "tokens_used": int(state.get("tokens_used", 0)) + response.usage.total_tokens,
            "current_stage": "understand_issue",
        }

    async def repository_recon_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("repository_recon", state)
        report = await ctx.ensure_checkout()
        repo_path = report.workspace_path

        meta = await _run_tracked_tool(
            ctx,
            tool_name="get_repository_metadata",
            input_summary={"repo_path": repo_path},
            fn=lambda: get_repository_metadata(
                GetRepositoryMetadataInput(repo_path=repo_path),
                cache=cache,
            ),
        )
        inventory = await _run_tracked_tool(
            ctx,
            tool_name="list_repository_files",
            input_summary={"repo_path": repo_path, "max_files": 500},
            fn=lambda: list_repository_files(
                ListRepositoryFilesInput(repo_path=repo_path, max_files=500),
                cache=cache,
            ),
        )
        symbols_out = await _run_tracked_tool(
            ctx,
            tool_name="find_symbols",
            input_summary={"repo_path": repo_path, "max_symbols": 500},
            fn=lambda: find_symbols(
                FindSymbolsInput(repo_path=repo_path, max_symbols=500),
                cache=cache,
            ),
        )

        resolved_commit_sha = (
            meta.commit_sha
            if (meta.commit_sha and re.fullmatch(r"[0-9a-f]{40}", meta.commit_sha.strip().lower()))
            else report.commit_sha
        )
        recon_payload = {
            "commit_sha": resolved_commit_sha,
            "metadata": meta.model_dump(mode="json"),
            "file_paths": [entry.path for entry in inventory.files],
            "total_files": inventory.total_scanned,
            "total_symbols": symbols_out.total_symbols,
        }
        art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="repo_recon",
            name="repo_recon",
            metadata=recon_payload,
        )
        return {
            "repo_path": repo_path,
            "commit_sha": resolved_commit_sha,
            "repo_recon_artifact_id": str(art_id),
            "current_stage": "repository_recon",
        }

    async def _require_repo_path(state: InvestigationState) -> str:
        """Return existing checkout directory or re-checkout on checkpoint resume."""
        repo_path = state.get("repo_path")
        if not repo_path or not Path(repo_path).is_dir():
            report = await ctx.ensure_checkout()
            return report.workspace_path
        return repo_path

    async def discover_files_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("discover_files", state)
        repo_path = await _require_repo_path(state)

        understanding_data = await _load_artifact(
            ctx.session_factory,
            str(state["issue_understanding_artifact_id"]),
        )
        understanding = IssueUnderstandingOutput.model_validate(understanding_data)
        recon_data = await _load_artifact(
            ctx.session_factory,
            str(state["repo_recon_artifact_id"]),
        )
        inventory_paths: list[str] = list(recon_data.get("file_paths") or [])

        scores: dict[str, int] = {}
        hits_by_file: dict[str, list[int]] = {}
        reasons_by_file: dict[str, list[str]] = {}

        def _add_hit(path: str, line: int | None, weight: int, reason: str) -> None:
            scores[path] = scores.get(path, 0) + weight
            if line is not None and line >= 1:
                lines = hits_by_file.setdefault(path, [])
                if line not in lines:
                    lines.append(line)
            reasons = reasons_by_file.setdefault(path, [])
            if reason not in reasons:
                reasons.append(reason)

        # 1. Filename hint matching against cached inventory.
        for hint_name in understanding.filenames[:_MAX_SEARCH_HINTS]:
            normalized_hint = hint_name.strip().replace("\\", "/").lower()
            if not normalized_hint:
                continue
            for inv_path in inventory_paths:
                inv_lower = inv_path.lower()
                if inv_lower == normalized_hint or inv_lower.endswith(f"/{normalized_hint}"):
                    _add_hit(inv_path, 1, 5, f"filename_match:{hint_name}")

        # 2. Symbol index lookup for identifiers.
        for ident in understanding.identifiers[:_MAX_SEARCH_HINTS]:
            cleaned = ident.strip()
            if not cleaned:
                continue
            sym_out = await _run_tracked_tool(
                ctx,
                tool_name="find_symbols",
                input_summary={"query": cleaned, "max_symbols": 20},
                fn=partial(
                    find_symbols,
                    FindSymbolsInput(repo_path=repo_path, query=cleaned, max_symbols=20),
                    cache=cache,
                ),
            )
            for sym in sym_out.symbols:
                _add_hit(sym.path, sym.line, 4, f"symbol:{sym.name}")

        # 3. Ripgrep search for identifiers and error strings.
        search_terms = list(
            dict.fromkeys(
                [
                    *(t.strip() for t in understanding.identifiers if t.strip()),
                    *(t.strip() for t in understanding.error_strings if t.strip()),
                ]
            )
        )[:_MAX_SEARCH_HINTS]
        for term in search_terms:
            try:
                search_out = await _run_tracked_tool(
                    ctx,
                    tool_name="search_code",
                    input_summary={"query": term[:64], "max_results": 20},
                    fn=partial(
                        search_code,
                        SearchCodeInput(repo_path=repo_path, query=term, max_results=20),
                    ),
                )
            except (FileNotFoundError, ToolTimeoutError, ToolSecurityError, RuntimeError):
                continue
            for match in search_out.matches:
                _add_hit(match.path, match.line_number, 3, f"search:{term[:40]}")

        ranked_files = sorted(
            scores.keys(),
            key=lambda p: (-scores[p], p),
        )[:_MAX_DISCOVERED_FILES]

        discovered_items = [
            {
                "path": path,
                "score": scores[path],
                "hit_lines": sorted(hits_by_file.get(path, [1]))[:5],
                "reasons": reasons_by_file.get(path, []),
            }
            for path in ranked_files
        ]
        art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="discovered_files",
            name="discovered_files",
            metadata={"candidates": discovered_items},
        )
        return {
            "discovered_files_artifact_id": str(art_id),
            "candidate_paths": ranked_files,
            "current_stage": "discover_files",
        }

    async def collect_evidence_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("collect_evidence", state)
        repo_path = await _require_repo_path(state)

        understanding = IssueUnderstandingOutput.model_validate(
            await _load_artifact(ctx.session_factory, str(state["issue_understanding_artifact_id"]))
        )
        discovered = await _load_artifact(
            ctx.session_factory,
            str(state["discovered_files_artifact_id"]),
        )
        candidates: list[dict[str, Any]] = list(discovered.get("candidates") or [])

        raw_snippets: list[dict[str, Any]] = []
        seen_ranges: set[tuple[str, int, int]] = set()
        related_test_paths: list[str] = []

        for item in candidates:
            rel_path = str(item["path"])
            hit_lines = list(item.get("hit_lines") or [1])
            for line_no in hit_lines[:2]:
                start_line = max(1, int(line_no) - _SNIPPET_CONTEXT_BEFORE)
                end_line = int(line_no) + _SNIPPET_CONTEXT_AFTER
                try:
                    read_out = await _run_tracked_tool(
                        ctx,
                        tool_name="read_file",
                        input_summary={
                            "path": rel_path,
                            "start_line": start_line,
                            "end_line": end_line,
                        },
                        fn=partial(
                            read_file,
                            ReadFileInput(
                                repo_path=repo_path,
                                relative_path=rel_path,
                                start_line=start_line,
                                end_line=end_line,
                                max_lines=60,
                                max_bytes=16_384,
                            ),
                        ),
                    )
                except (FileNotFoundError, ToolSecurityError, ValueError):
                    continue
                key = (read_out.path, read_out.start_line, read_out.end_line)
                if key not in seen_ranges and read_out.content.strip():
                    seen_ranges.add(key)
                    raw_snippets.append(
                        {
                            "path": read_out.path,
                            "start_line": read_out.start_line,
                            "end_line": read_out.end_line,
                            "snippet": read_out.content,
                            "reason": ",".join(item.get("reasons") or []),
                        }
                    )

            # Find related tests for top source files.
            if not rel_path.startswith("tests/") and len(related_test_paths) < 4:
                try:
                    tests_out = await _run_tracked_tool(
                        ctx,
                        tool_name="find_tests_for_file",
                        input_summary={"path": rel_path},
                        fn=partial(
                            find_tests_for_file,
                            FindTestsForFileInput(repo_path=repo_path, relative_path=rel_path),
                            cache=cache,
                        ),
                    )
                    for cand in tests_out.candidates[:2]:
                        if cand.path not in related_test_paths:
                            related_test_paths.append(cand.path)
                except (FileNotFoundError, ToolSecurityError, ValueError):
                    pass

        for test_path in related_test_paths[:3]:
            try:
                read_out = await _run_tracked_tool(
                    ctx,
                    tool_name="read_file",
                    input_summary={"path": test_path, "start_line": 1, "end_line": 50},
                    fn=partial(
                        read_file,
                        ReadFileInput(
                            repo_path=repo_path,
                            relative_path=test_path,
                            start_line=1,
                            end_line=50,
                            max_lines=50,
                            max_bytes=12_288,
                        ),
                    ),
                )
            except (FileNotFoundError, ToolSecurityError, ValueError):
                continue
            key = (read_out.path, read_out.start_line, read_out.end_line)
            if key not in seen_ranges and read_out.content.strip():
                seen_ranges.add(key)
                raw_snippets.append(
                    {
                        "path": read_out.path,
                        "start_line": read_out.start_line,
                        "end_line": read_out.end_line,
                        "snippet": read_out.content,
                        "reason": "related_test",
                    }
                )

        bounded = _trim_evidence_to_budget(
            understanding,
            raw_snippets,
            max_request_tokens=ctx.settings.LLM_MAX_REQUEST_TOKENS,
            max_completion_tokens=ctx.settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS,
        )
        art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="evidence_bundle",
            name="evidence_bundle",
            metadata={"snippets": bounded, "raw_candidate_count": len(raw_snippets)},
        )
        return {
            "evidence_artifact_id": str(art_id),
            "current_stage": "collect_evidence",
        }

    async def investigate_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("investigate", state)
        llm_calls = int(state.get("llm_calls", 0))
        if llm_calls >= MAX_LLM_CALLS_PER_RUN:
            raise RuntimeError("Exceeded maximum LLM calls per run")

        understanding = IssueUnderstandingOutput.model_validate(
            await _load_artifact(ctx.session_factory, str(state["issue_understanding_artifact_id"]))
        )
        evidence_data = await _load_artifact(
            ctx.session_factory,
            str(state["evidence_artifact_id"]),
        )
        snippets: list[dict[str, Any]] = list(evidence_data.get("snippets") or [])
        sys_msg, usr_msg = build_investigate_prompts(understanding, snippets, is_refine=False)

        try:
            response = await ctx.router.generate(
                LLMRequest(
                    task_id=str(ctx.task_id),
                    run_id=str(ctx.run_id),
                    node="investigate",
                    system_message=sys_msg,
                    user_message=usr_msg,
                    response_schema=LLMInvestigationDraft,
                    max_output_tokens=ctx.settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS,
                    temperature=0.0,
                    reasoning_effort="medium",
                )
            )
        except BudgetExceededError as exc:
            raise _budget_exhausted_error("investigate") from exc

        assert isinstance(response.parsed, LLMInvestigationDraft)
        art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="draft_report",
            name="draft_report",
            metadata=response.parsed.model_dump(mode="json"),
        )
        return {
            "draft_report_artifact_id": str(art_id),
            "llm_calls": llm_calls + 1,
            "tokens_used": int(state.get("tokens_used", 0)) + response.usage.total_tokens,
            "current_stage": "investigate",
        }

    async def verify_report_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("verify_report", state)
        repo_path = await _require_repo_path(state)
        repo_root = Path(repo_path)

        draft = LLMInvestigationDraft.model_validate(
            await _load_artifact(ctx.session_factory, str(state["draft_report_artifact_id"]))
        )

        verified_evidence: list[CodeEvidence] = []
        verified_ids: set[str] = set()

        for ev in draft.evidence:
            try:
                actual = await _run_tracked_tool(
                    ctx,
                    tool_name="read_file",
                    input_summary={
                        "path": ev.path,
                        "start_line": ev.start_line,
                        "end_line": ev.end_line,
                    },
                    fn=partial(
                        read_file,
                        ReadFileInput(
                            repo_path=repo_path,
                            relative_path=ev.path,
                            start_line=ev.start_line,
                            end_line=ev.end_line,
                            max_lines=max(1, ev.end_line - ev.start_line + 1),
                            max_bytes=32_768,
                        ),
                    ),
                )
            except (FileNotFoundError, ToolSecurityError, ValueError):
                continue

            if _snippet_matches_actual(ev.snippet, actual.content):
                verified_ids.add(ev.id)
                verified_evidence.append(
                    CodeEvidence(
                        id=ev.id,
                        path=actual.path,
                        start_line=ev.start_line,
                        end_line=ev.end_line,
                        snippet=actual.content,
                        verified=True,
                    )
                )

        # Drop claims without verified evidence.
        verified_facts: list[InvestigationFact] = []
        for fact in draft.facts:
            kept_ids = [eid for eid in fact.evidence_ids if eid in verified_ids]
            if kept_ids:
                verified_facts.append(
                    InvestigationFact(statement=fact.statement, evidence_ids=kept_ids)
                )

        verified_hypotheses: list[InvestigationHypothesis] = []
        for hyp in draft.hypotheses:
            kept_ids = [eid for eid in hyp.evidence_ids if eid in verified_ids]
            if kept_ids:
                verified_hypotheses.append(
                    InvestigationHypothesis(
                        description=hyp.description,
                        evidence_ids=kept_ids,
                        confidence=hyp.confidence,
                    )
                )

        verified_files: list[RelevantFile] = []
        for rf in draft.relevant_files:
            try:
                target, safe_rel = validate_repo_path(repo_root, rf.path)
            except ToolSecurityError:
                continue
            if target.is_file():
                verified_files.append(RelevantFile(path=safe_rel, reason=rf.reason))

        outcome = draft.outcome
        missing_info = list(draft.missing_information)
        next_step = draft.recommended_next_step
        refine_attempts = int(state.get("refine_attempts", 0))
        llm_calls = int(state.get("llm_calls", 0))

        will_refine = (
            len(verified_evidence) == 0
            and refine_attempts == 0
            and llm_calls < MAX_LLM_CALLS_PER_RUN
            and outcome not in {"needs_clarification", "out_of_scope"}
        )

        if len(verified_evidence) == 0 and not will_refine and outcome == "investigated":
            outcome = "needs_clarification"
            note = "No cited code evidence could be verified against the checked-out repository."
            if note not in missing_info:
                missing_info.append(note)
            next_step = (
                "Provide additional reproduction context or confirm target file paths "
                "before planning."
            )

        verified_draft = LLMInvestigationDraft(
            outcome=outcome,
            issue_summary=draft.issue_summary,
            expected_behavior=draft.expected_behavior,
            observed_behavior=draft.observed_behavior,
            relevant_files=verified_files,
            evidence=verified_evidence,
            facts=verified_facts,
            hypotheses=verified_hypotheses,
            missing_information=missing_info,
            recommended_next_step=next_step,
        )
        art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="draft_report",
            name="verified_draft",
            metadata=verified_draft.model_dump(mode="json"),
        )
        return {
            "draft_report_artifact_id": str(art_id),
            "verified_evidence_count": len(verified_evidence),
            "outcome": outcome,
            "current_stage": "verify_report",
        }

    async def refine_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("refine", state)
        llm_calls = int(state.get("llm_calls", 0))
        if llm_calls >= MAX_LLM_CALLS_PER_RUN:
            raise RuntimeError("Exceeded maximum LLM calls per run")

        repo_path = await _require_repo_path(state)

        understanding = IssueUnderstandingOutput.model_validate(
            await _load_artifact(ctx.session_factory, str(state["issue_understanding_artifact_id"]))
        )
        recon_data = await _load_artifact(
            ctx.session_factory,
            str(state["repo_recon_artifact_id"]),
        )
        entry_points: list[str] = list((recon_data.get("metadata") or {}).get("entry_points") or [])
        inventory_paths: list[str] = list(recon_data.get("file_paths") or [])

        # Broaden search using fallback tokens from summary/observed behavior & entry points.
        tokens = _IDENT_TOKEN_RE.findall(
            f"{understanding.issue_summary} {understanding.observed_behavior}"
        )
        broadened_queries = list(dict.fromkeys([t for t in tokens if len(t) >= 4]))[:6]

        raw_snippets: list[dict[str, Any]] = []
        seen_paths: set[str] = set()

        for query in broadened_queries:
            try:
                search_out = await _run_tracked_tool(
                    ctx,
                    tool_name="search_code",
                    input_summary={"query": query[:64], "max_results": 10},
                    fn=partial(
                        search_code,
                        SearchCodeInput(repo_path=repo_path, query=query, max_results=10),
                    ),
                )
                for match in search_out.matches[:3]:
                    if match.path in seen_paths:
                        continue
                    seen_paths.add(match.path)
                    start_line = max(1, match.line_number - _SNIPPET_CONTEXT_BEFORE)
                    end_line = match.line_number + _SNIPPET_CONTEXT_AFTER
                    read_out = await _run_tracked_tool(
                        ctx,
                        tool_name="read_file",
                        input_summary={
                            "path": match.path,
                            "start_line": start_line,
                            "end_line": end_line,
                        },
                        fn=partial(
                            read_file,
                            ReadFileInput(
                                repo_path=repo_path,
                                relative_path=match.path,
                                start_line=start_line,
                                end_line=end_line,
                                max_lines=60,
                                max_bytes=16_384,
                            ),
                        ),
                    )
                    if read_out.content.strip():
                        raw_snippets.append(
                            {
                                "path": read_out.path,
                                "start_line": read_out.start_line,
                                "end_line": read_out.end_line,
                                "snippet": read_out.content,
                                "reason": f"refine_search:{query}",
                            }
                        )
            except (
                FileNotFoundError,
                ToolTimeoutError,
                ToolSecurityError,
                ValueError,
                RuntimeError,
            ):
                continue

        # Also include top entry points / Python source files if still sparse.
        fallback_paths = [
            *(p for p in entry_points if p.endswith(".py")),
            *(p for p in inventory_paths if p.endswith(".py") and not p.startswith("tests/")),
        ]
        for path in fallback_paths[:5]:
            if path in seen_paths:
                continue
            seen_paths.add(path)
            try:
                read_out = await _run_tracked_tool(
                    ctx,
                    tool_name="read_file",
                    input_summary={"path": path, "start_line": 1, "end_line": 60},
                    fn=partial(
                        read_file,
                        ReadFileInput(
                            repo_path=repo_path,
                            relative_path=path,
                            start_line=1,
                            end_line=60,
                            max_lines=60,
                            max_bytes=16_384,
                        ),
                    ),
                )
            except (FileNotFoundError, ToolSecurityError, ValueError):
                continue
            if read_out.content.strip():
                raw_snippets.append(
                    {
                        "path": read_out.path,
                        "start_line": read_out.start_line,
                        "end_line": read_out.end_line,
                        "snippet": read_out.content,
                        "reason": "refine_fallback_file",
                    }
                )

        bounded = _trim_evidence_to_budget(
            understanding,
            raw_snippets,
            max_request_tokens=ctx.settings.LLM_MAX_REQUEST_TOKENS,
            max_completion_tokens=ctx.settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS,
        )
        ev_art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="evidence_bundle",
            name="refine_evidence",
            metadata={"snippets": bounded, "raw_candidate_count": len(raw_snippets)},
        )

        sys_msg, usr_msg = build_investigate_prompts(understanding, bounded, is_refine=True)
        try:
            response = await ctx.router.generate(
                LLMRequest(
                    task_id=str(ctx.task_id),
                    run_id=str(ctx.run_id),
                    node="refine",
                    system_message=sys_msg,
                    user_message=usr_msg,
                    response_schema=LLMInvestigationDraft,
                    max_output_tokens=ctx.settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS,
                    temperature=0.0,
                    reasoning_effort="medium",
                )
            )
        except BudgetExceededError as exc:
            raise _budget_exhausted_error("refine") from exc

        assert isinstance(response.parsed, LLMInvestigationDraft)
        draft_art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="draft_report",
            name="refine_draft",
            metadata=response.parsed.model_dump(mode="json"),
        )
        return {
            "evidence_artifact_id": str(ev_art_id),
            "draft_report_artifact_id": str(draft_art_id),
            "refine_attempts": int(state.get("refine_attempts", 0)) + 1,
            "llm_calls": llm_calls + 1,
            "tokens_used": int(state.get("tokens_used", 0)) + response.usage.total_tokens,
            "current_stage": "refine",
        }

    async def finalize_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("finalize", state)
        llm_calls = int(state.get("llm_calls", 0))
        tokens_used = int(state.get("tokens_used", 0))
        commit_sha = state.get("commit_sha")

        metadata = InvestigationRunMetadata(
            llm_calls=llm_calls,
            tokens=tokens_used,
            model=ctx.settings.LLM_PRIMARY_MODEL,
            prompt_version=PROMPT_VERSION,
            commit_sha=commit_sha,
        )

        if state.get("needs_clarification_early") or state.get("out_of_scope_early"):
            understanding = IssueUnderstandingOutput.model_validate(
                await _load_artifact(
                    ctx.session_factory,
                    str(state["issue_understanding_artifact_id"]),
                )
            )
            if understanding.out_of_scope:
                outcome: Literal["investigated", "needs_clarification", "out_of_scope"] = (
                    "out_of_scope"
                )
                next_step = (
                    understanding.out_of_scope_reason
                    or "Task falls outside MVP Python + pytest investigation scope."
                )
            else:
                outcome = "needs_clarification"
                next_step = "Request clarification from the user before proceeding."

            report = InvestigationReport(
                outcome=outcome,
                issue_summary=understanding.issue_summary,
                expected_behavior=understanding.expected_behavior,
                observed_behavior=understanding.observed_behavior,
                relevant_files=[],
                evidence=[],
                facts=[],
                hypotheses=[],
                missing_information=understanding.missing_information,
                recommended_next_step=next_step,
                metadata=metadata,
            )
        else:
            draft = LLMInvestigationDraft.model_validate(
                await _load_artifact(ctx.session_factory, str(state["draft_report_artifact_id"]))
            )
            report = InvestigationReport(
                outcome=draft.outcome,
                issue_summary=draft.issue_summary,
                expected_behavior=draft.expected_behavior,
                observed_behavior=draft.observed_behavior,
                relevant_files=draft.relevant_files,
                evidence=draft.evidence,
                facts=draft.facts,
                hypotheses=draft.hypotheses,
                missing_information=draft.missing_information,
                recommended_next_step=draft.recommended_next_step,
                metadata=metadata,
            )

        art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="investigation_report",
            name="investigation_report",
            metadata=report.model_dump(mode="json"),
        )
        stage_name = (
            "needs_clarification"
            if report.outcome == "needs_clarification"
            else ("out_of_scope" if report.outcome == "out_of_scope" else "investigation_complete")
        )
        return {
            "final_report_artifact_id": str(art_id),
            "outcome": report.outcome,
            "current_stage": stage_name,
        }

    async def create_plan_node(state: InvestigationState) -> dict[str, Any]:
        blocking_errors = list(state.get("plan_blocking_errors") or [])
        is_repair = bool(blocking_errors)
        node_name = "repair_plan" if is_repair else "create_plan"
        await _enter_node(node_name, state)

        understanding = IssueUnderstandingOutput.model_validate(
            await _load_artifact(ctx.session_factory, str(state["issue_understanding_artifact_id"]))
        )
        report = InvestigationReport.model_validate(
            await _load_artifact(ctx.session_factory, str(state["final_report_artifact_id"]))
        )
        recon_data = await _load_artifact(
            ctx.session_factory,
            str(state["repo_recon_artifact_id"]),
        )
        test_framework = str((recon_data.get("metadata") or {}).get("test_framework") or "unknown")

        previous_plan: ImplementationPlan | None = None
        if is_repair and state.get("plan_draft_artifact_id"):
            previous_plan = ImplementationPlan.model_validate(
                await _load_artifact(ctx.session_factory, str(state["plan_draft_artifact_id"]))
            )
        elif state.get("previous_plan_artifact_id"):
            prev_payload = await _load_artifact(
                ctx.session_factory,
                str(state["previous_plan_artifact_id"]),
            )
            previous_plan = ImplementationPlan.model_validate(
                prev_payload.get("plan", prev_payload)
            )

        max_out = ctx.settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS
        sys_msg, usr_msg = build_trimmed_create_plan_prompts(
            understanding=understanding,
            report=report,
            test_framework=test_framework,
            max_steps=ctx.settings.PLAN_MAX_STEPS,
            max_files=ctx.settings.PLAN_MAX_FILES,
            max_request_tokens=ctx.settings.LLM_MAX_REQUEST_TOKENS,
            max_completion_tokens=max_out,
            previous_plan=previous_plan,
            blocking_errors=blocking_errors or None,
            reviewer_feedback=state.get("reviewer_feedback"),
        )

        try:
            response = await ctx.router.generate(
                LLMRequest(
                    task_id=str(ctx.task_id),
                    run_id=str(ctx.run_id),
                    node=node_name,
                    system_message=sys_msg,
                    user_message=usr_msg,
                    response_schema=ImplementationPlan,
                    max_output_tokens=max_out,
                    temperature=0.0,
                    reasoning_effort="medium",
                )
            )
        except BudgetExceededError as exc:
            raise _budget_exhausted_error(node_name) from exc

        assert isinstance(response.parsed, ImplementationPlan)
        plan = response.parsed
        plan_hash = compute_plan_hash(plan)
        plan_version = int(state.get("plan_version") or 1)
        revision_round = int(state.get("revision_round") or 0)
        repair_attempts = int(state.get("plan_repair_attempts") or 0) + (1 if is_repair else 0)

        draft_art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="implementation_plan_draft",
            name="plan_draft",
            metadata=plan.model_dump(mode="json"),
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="planner",
            event_type="plan_generated",
            payload={
                "plan_version": plan_version,
                "content_hash": plan_hash,
                "steps_count": len(plan.steps),
                "files_count": len(plan.files_to_change),
                "is_repair": is_repair,
                "revision_round": revision_round,
            },
        )
        return {
            "plan_draft_artifact_id": str(draft_art_id),
            "plan_version": plan_version,
            "plan_hash": plan_hash,
            "plan_repair_attempts": repair_attempts,
            "llm_calls": int(state.get("llm_calls", 0)) + 1,
            "tokens_used": int(state.get("tokens_used", 0)) + response.usage.total_tokens,
            "current_stage": node_name,
        }

    async def validate_plan_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("validate_plan", state)
        repo_path = state.get("repo_path")
        if not repo_path or not Path(repo_path).is_dir():
            checkout_report = await ctx.ensure_checkout()
            repo_path = checkout_report.workspace_path
        repo_root = Path(repo_path)

        draft_plan = ImplementationPlan.model_validate(
            await _load_artifact(ctx.session_factory, str(state["plan_draft_artifact_id"]))
        )
        report = InvestigationReport.model_validate(
            await _load_artifact(ctx.session_factory, str(state["final_report_artifact_id"]))
        )
        relevant_files = [rf.path for rf in report.relevant_files]
        repair_attempts = int(state.get("plan_repair_attempts") or 0)

        validation = validate_plan_against_repo(
            draft_plan,
            repo_root=repo_root,
            relevant_files=relevant_files,
            max_steps=ctx.settings.PLAN_MAX_STEPS,
            max_files=ctx.settings.PLAN_MAX_FILES,
            repair_attempts=repair_attempts,
        )

        plan_version = int(state.get("plan_version") or 1)
        plan_hash = str(state.get("plan_hash") or compute_plan_hash(draft_plan))
        revision_round = int(state.get("revision_round") or 0)
        will_repair = (not validation.valid) and (repair_attempts == 0)

        if will_repair:
            await ctx.audit.record_event(
                ctx.run_id,
                agent="planner",
                event_type="plan_validated",
                payload={
                    "plan_version": plan_version,
                    "content_hash": plan_hash,
                    "valid": False,
                    "blocking_errors": validation.blocking_errors,
                    "warnings": validation.warnings,
                    "repair_attempts": repair_attempts,
                    "will_repair": True,
                },
            )
            return {
                "plan_valid": False,
                "plan_blocking_errors": validation.blocking_errors,
                "current_stage": "validate_plan",
            }

        artifact_payload = PlanArtifactMetadata(
            version=plan_version,
            plan=draft_plan,
            content_hash=plan_hash,
            validation=validation,
            commit_sha=state.get("commit_sha"),
            revision_round=revision_round,
        ).model_dump(mode="json")
        art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="implementation_plan",
            name=f"implementation_plan_v{plan_version}",
            metadata=artifact_payload,
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="planner",
            event_type="plan_validated",
            payload={
                "artifact_id": str(art_id),
                "plan_version": plan_version,
                "content_hash": plan_hash,
                "valid": validation.valid,
                "blocking_errors": validation.blocking_errors,
                "warnings": validation.warnings,
                "repair_attempts": repair_attempts,
                "will_repair": False,
            },
        )
        return {
            "plan_artifact_id": str(art_id),
            "plan_version": plan_version,
            "plan_hash": plan_hash,
            "plan_valid": validation.valid,
            "plan_blocking_errors": validation.blocking_errors,
            "repo_path": repo_path,
            "current_stage": "plan_validated" if validation.valid else "plan_invalid",
        }

    async def await_plan_approval_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("await_plan_approval", state)
        plan_artifact_id = UUID(str(state["plan_artifact_id"]))
        plan_version = int(state.get("plan_version") or 1)
        plan_hash = str(state["plan_hash"])

        async with ctx.session_factory() as session:
            approval = (
                await session.execute(
                    select(Approval)
                    .where(
                        Approval.run_id == ctx.run_id,
                        Approval.approval_type == "plan_approval",
                        Approval.plan_artifact_id == plan_artifact_id,
                    )
                    .order_by(Approval.created_at.desc(), Approval.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

            if approval is None:
                now = datetime.now(UTC)
                expires_at = now + timedelta(minutes=ctx.settings.APPROVAL_TIMEOUT_MINUTES)
                approval = Approval(
                    id=uuid.uuid4(),
                    run_id=ctx.run_id,
                    approval_type="plan_approval",
                    status="pending",
                    plan_artifact_id=plan_artifact_id,
                    plan_version=plan_version,
                    plan_hash=plan_hash,
                    expires_at=expires_at,
                )
                session.add(approval)

                task = (
                    await session.execute(select(Task).where(Task.id == ctx.task_id))
                ).scalar_one_or_none()
                run = (
                    await session.execute(select(TaskRun).where(TaskRun.id == ctx.run_id))
                ).scalar_one_or_none()
                if task is not None:
                    task.status = TaskStatus.AWAITING_PLAN_APPROVAL
                    task.current_stage = "await_plan_approval"
                if run is not None:
                    run.status = TaskStatus.AWAITING_PLAN_APPROVAL

                session.add(
                    AgentEvent(
                        run_id=ctx.run_id,
                        agent="planner",
                        event_type="approval_requested",
                        payload={
                            "approval_id": str(approval.id),
                            "plan_artifact_id": str(plan_artifact_id),
                            "plan_version": plan_version,
                            "plan_hash": plan_hash,
                            "expires_at": expires_at.isoformat(),
                        },
                    )
                )
                await session.commit()

            approval_id = approval.id

        _ = interrupt(
            {
                "approval_id": str(approval_id),
                "plan_artifact_id": str(plan_artifact_id),
                "plan_version": plan_version,
                "plan_hash": plan_hash,
            }
        )

        # Resumed: read Approval row from PostgreSQL as the single source of truth.
        async with ctx.session_factory() as session:
            fresh_approval = (
                await session.execute(
                    select(Approval)
                    .where(Approval.id == approval_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if fresh_approval is None or fresh_approval.decision is None:
                raise RuntimeError(
                    f"Approval {approval_id} has no recorded decision on checkpoint resume"
                )

            task = (await session.execute(select(Task).where(Task.id == ctx.task_id))).scalar_one()
            run = (
                await session.execute(select(TaskRun).where(TaskRun.id == ctx.run_id))
            ).scalar_one()
            now = datetime.now(UTC)

            if fresh_approval.decision == "approved":
                task.status = TaskStatus.PLANNING_APPROVED
                task.current_stage = "planning_approved"
                run.status = TaskStatus.PLANNING_APPROVED
                if fresh_approval.applied_at is None:
                    fresh_approval.applied_at = now
                session.add(
                    AgentEvent(
                        run_id=ctx.run_id,
                        agent="planner",
                        event_type="plan_approved",
                        payload={
                            "approval_id": str(fresh_approval.id),
                            "plan_artifact_id": str(plan_artifact_id),
                            "plan_version": plan_version,
                            "plan_hash": plan_hash,
                            "decided_by": (
                                str(fresh_approval.decided_by)
                                if fresh_approval.decided_by
                                else None
                            ),
                        },
                    )
                )
                await session.commit()
                return {
                    "approval_id": str(fresh_approval.id),
                    "approval_decision": "approved",
                    "current_stage": "planning_approved",
                }

            if fresh_approval.decision == "rejected":
                task.status = TaskStatus.CANCELLED
                task.failure_reason = "PLAN_REJECTED"
                task.current_stage = "await_plan_approval"
                run.status = TaskStatus.CANCELLED
                if run.completed_at is None:
                    run.completed_at = now
                if fresh_approval.applied_at is None:
                    fresh_approval.applied_at = now
                session.add(
                    AgentEvent(
                        run_id=ctx.run_id,
                        agent="planner",
                        event_type="plan_rejected",
                        payload={
                            "approval_id": str(fresh_approval.id),
                            "plan_artifact_id": str(plan_artifact_id),
                            "plan_version": plan_version,
                            "plan_hash": plan_hash,
                            "comment": fresh_approval.comment,
                        },
                    )
                )
                await session.commit()
                return {
                    "approval_id": str(fresh_approval.id),
                    "approval_decision": "rejected",
                    "failure_reason": "PLAN_REJECTED",
                    "current_stage": "await_plan_approval",
                }

            if fresh_approval.decision == "revision_requested":
                next_round = int(state.get("revision_round") or 0) + 1
                next_version = plan_version + 1
                task.status = TaskStatus.ANALYZING
                task.current_stage = "planning_revision"
                run.status = TaskStatus.ANALYZING
                if fresh_approval.applied_at is None:
                    fresh_approval.applied_at = now
                session.add(
                    AgentEvent(
                        run_id=ctx.run_id,
                        agent="planner",
                        event_type="plan_revision_requested",
                        payload={
                            "approval_id": str(fresh_approval.id),
                            "plan_artifact_id": str(plan_artifact_id),
                            "plan_version": plan_version,
                            "next_plan_version": next_version,
                            "revision_round": next_round,
                            "comment": fresh_approval.comment,
                        },
                    )
                )
                await session.commit()
                return {
                    "approval_id": str(fresh_approval.id),
                    "approval_decision": "revision_requested",
                    "revision_round": next_round,
                    "plan_version": next_version,
                    "previous_plan_artifact_id": str(plan_artifact_id),
                    "reviewer_feedback": fresh_approval.comment,
                    "plan_blocking_errors": [],
                    "plan_repair_attempts": 0,
                    "plan_valid": False,
                    "current_stage": "planning_revision",
                }

            raise RuntimeError(f"Unsupported approval decision: {fresh_approval.decision!r}")

    def _route_after_understand(
        state: InvestigationState,
    ) -> Literal["finalize", "repository_recon"]:
        if state.get("needs_clarification_early") or state.get("out_of_scope_early"):
            return "finalize"
        return "repository_recon"

    def _route_after_verify(
        state: InvestigationState,
    ) -> Literal["refine", "finalize"]:
        if (
            int(state.get("verified_evidence_count", 0)) == 0
            and int(state.get("refine_attempts", 0)) == 0
            and int(state.get("llm_calls", 0)) < MAX_LLM_CALLS_PER_RUN
            and state.get("outcome") not in {"needs_clarification", "out_of_scope"}
        ):
            return "refine"
        return "finalize"

    def _route_after_finalize(
        state: InvestigationState,
    ) -> Literal["create_plan", "__end__"]:
        if state.get("outcome") == "investigated":
            return "create_plan"
        return "__end__"

    def _route_after_validate_plan(
        state: InvestigationState,
    ) -> Literal["create_plan", "await_plan_approval", "__end__"]:
        if not state.get("plan_valid") and int(state.get("plan_repair_attempts") or 0) == 0:
            return "create_plan"
        if state.get("plan_valid"):
            return "await_plan_approval"
        return "__end__"

    def _route_after_approval(
        state: InvestigationState,
    ) -> Literal["create_plan", "coding_entry", "__end__"]:
        decision = state.get("approval_decision")
        if decision == "revision_requested":
            return "create_plan"
        if decision == "approved" and include_coding:
            return "coding_entry"
        return "__end__"

    def _route_after_apply_edits(
        state: InvestigationState,
    ) -> Literal["generate_edits", "inspect_diff"]:
        if state.get("current_stage") == "apply_edits_retry":
            return "generate_edits"
        return "inspect_diff"

    def _route_after_run_relevant(
        state: InvestigationState,
    ) -> Literal["rerun_failed", "run_broad_tests"]:
        if state.get("test_outcome") == "code_failure":
            return "rerun_failed"
        return "run_broad_tests"

    def _route_after_repair_decision(
        state: InvestigationState,
    ) -> Literal["repair", "review", "finalize_verification"]:
        action = state.get("repair_decision_action")
        if action == "repair":
            return "repair"
        if action == "review":
            return "review"
        return "finalize_verification"

    def _route_after_repair(
        state: InvestigationState,
    ) -> Literal["run_relevant_tests", "finalize_verification"]:
        if state.get("repair_decision_action") == "rerun":
            return "run_relevant_tests"
        return "finalize_verification"

    def _route_after_final_review(
        state: InvestigationState,
    ) -> Literal["publish_pr", "__end__"]:
        if state.get("final_review_decision") == "approved" and include_publish:
            return "publish_pr"
        return "__end__"

    async def publish_pr_node(state: InvestigationState) -> dict[str, Any]:
        from worker.runner import _build_github_client

        gh = ctx.github_write_client
        owns_gh = False
        if gh is None:
            gh = _build_github_client(ctx.settings)
            owns_gh = True
        try:
            return await run_publish_sequence(
                ctx,
                state,
                github_client=gh,
                sleep_fn=ctx.publish_sleep_fn,
                on_before_node=on_before_node,
            )
        finally:
            if owns_gh:
                await gh.aclose()

    graph: StateGraph[InvestigationState, Any, Any, Any] = StateGraph(InvestigationState)
    graph.add_node("understand_issue", understand_issue_node)
    graph.add_node("repository_recon", repository_recon_node)
    graph.add_node("discover_files", discover_files_node)
    graph.add_node("collect_evidence", collect_evidence_node)
    graph.add_node("investigate", investigate_node)
    graph.add_node("verify_report", verify_report_node)
    graph.add_node("refine", refine_node)
    graph.add_node("finalize", finalize_node)
    if not stop_after_investigation:
        graph.add_node("create_plan", create_plan_node)
        graph.add_node("validate_plan", validate_plan_node)
        graph.add_node("await_plan_approval", await_plan_approval_node)
        if include_coding:
            coding_nodes = build_coding_nodes(ctx)

            def _wrap_coding_node(
                node_name: str,
                fn: Callable[[InvestigationState], Awaitable[dict[str, Any]]],
            ) -> Callable[[InvestigationState], Coroutine[Any, Any, dict[str, Any]]]:
                async def _node(state: InvestigationState) -> dict[str, Any]:
                    if on_before_node is not None:
                        await on_before_node(node_name)
                    return await fn(state)

                return _node

            for coding_node_name, coding_node_fn in coding_nodes.items():
                graph.add_node(
                    coding_node_name,
                    cast(Any, _wrap_coding_node(coding_node_name, coding_node_fn)),
                )
            if include_testing:
                testing_nodes = build_testing_nodes(
                    ctx,
                    tool_cache=cache,
                    include_repair_and_review=include_verification,
                )
                for test_node_name, test_node_fn in testing_nodes.items():
                    graph.add_node(
                        test_node_name,
                        cast(Any, _wrap_coding_node(test_node_name, test_node_fn)),
                    )
                if include_verification:
                    ver_nodes = build_verification_nodes(ctx)
                    for ver_node_name, ver_node_fn in ver_nodes.items():
                        graph.add_node(
                            ver_node_name,
                            cast(Any, _wrap_coding_node(ver_node_name, ver_node_fn)),
                        )
                    if include_publish:
                        graph.add_node(
                            "await_final_review",
                            cast(
                                Any,
                                _wrap_coding_node(
                                    "await_final_review", build_final_review_node(ctx)
                                ),
                            ),
                        )
                        graph.add_node(
                            "publish_pr",
                            cast(Any, _wrap_coding_node("publish_pr", publish_pr_node)),
                        )

    graph.add_edge(START, "understand_issue")
    graph.add_conditional_edges(
        "understand_issue",
        _route_after_understand,
        {"finalize": "finalize", "repository_recon": "repository_recon"},
    )
    graph.add_edge("repository_recon", "discover_files")
    graph.add_edge("discover_files", "collect_evidence")
    graph.add_edge("collect_evidence", "investigate")
    graph.add_edge("investigate", "verify_report")
    graph.add_conditional_edges(
        "verify_report",
        _route_after_verify,
        {"refine": "refine", "finalize": "finalize"},
    )
    graph.add_edge("refine", "verify_report")
    if stop_after_investigation:
        graph.add_edge("finalize", END)
    else:
        graph.add_conditional_edges(
            "finalize",
            _route_after_finalize,
            {"create_plan": "create_plan", "__end__": END},
        )
        graph.add_edge("create_plan", "validate_plan")
        graph.add_conditional_edges(
            "validate_plan",
            _route_after_validate_plan,
            {
                "create_plan": "create_plan",
                "await_plan_approval": "await_plan_approval",
                "__end__": END,
            },
        )
        graph.add_conditional_edges(
            "await_plan_approval",
            _route_after_approval,
            (
                {
                    "create_plan": "create_plan",
                    "coding_entry": "coding_entry",
                    "__end__": END,
                }
                if include_coding
                else {"create_plan": "create_plan", "__end__": END}
            ),
        )
        if include_coding:
            graph.add_edge("coding_entry", "create_sandbox")
            graph.add_edge("create_sandbox", "inspect_files")
            graph.add_edge("inspect_files", "generate_edits")
            graph.add_edge("generate_edits", "validate_edits")
            graph.add_edge("validate_edits", "apply_edits")
            graph.add_conditional_edges(
                "apply_edits",
                _route_after_apply_edits,
                {"generate_edits": "generate_edits", "inspect_diff": "inspect_diff"},
            )
            graph.add_edge("inspect_diff", "static_checks")
            graph.add_edge("static_checks", "finalize_coding")
            if include_testing:
                graph.add_edge("finalize_coding", "detect_test_setup")
                graph.add_edge("detect_test_setup", "prepare_environment")
                graph.add_edge("prepare_environment", "select_tests")
                graph.add_edge("select_tests", "baseline_relevant_tests")
                graph.add_edge("baseline_relevant_tests", "run_relevant_tests")
                graph.add_conditional_edges(
                    "run_relevant_tests",
                    _route_after_run_relevant,
                    {"rerun_failed": "rerun_failed", "run_broad_tests": "run_broad_tests"},
                )
                graph.add_edge("rerun_failed", "run_broad_tests")
                graph.add_edge("run_broad_tests", "aggregate_tests")
                if include_verification:
                    graph.add_edge("aggregate_tests", "repair_decision")
                    graph.add_conditional_edges(
                        "repair_decision",
                        _route_after_repair_decision,
                        {
                            "repair": "repair",
                            "review": "review",
                            "finalize_verification": "finalize_verification",
                        },
                    )
                    graph.add_conditional_edges(
                        "repair",
                        _route_after_repair,
                        {
                            "run_relevant_tests": "run_relevant_tests",
                            "finalize_verification": "finalize_verification",
                        },
                    )
                    graph.add_edge("review", "verify_review")
                    graph.add_edge("verify_review", "finalize_verification")
                    if include_publish:
                        graph.add_edge("finalize_verification", "await_final_review")
                        graph.add_conditional_edges(
                            "await_final_review",
                            _route_after_final_review,
                            {"publish_pr": "publish_pr", "__end__": END},
                        )
                        graph.add_edge("publish_pr", END)
                    else:
                        graph.add_edge("finalize_verification", END)
                else:
                    graph.add_edge("aggregate_tests", END)
            else:
                graph.add_edge("finalize_coding", END)

    return graph.compile(checkpointer=checkpointer)


def _budget_exhausted_error(stage: str) -> Exception:
    from worker.runner import WorkerStageError

    return WorkerStageError(
        "Task token budget exhausted",
        failure_reason="BUDGET_EXHAUSTED",
        stage=stage,
    )


async def run_stage_b_investigation_pipeline(
    ctx: WorkerExecutionContext,
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    stop_after_investigation: bool = False,
) -> PipelineResult:
    """Execute or resume the LangGraph investigation and planning workflow."""
    from worker.runner import PipelineResult, WorkerStageError

    snapshot_artifact_id = await _find_issue_snapshot_artifact_id(ctx.session_factory, ctx.run_id)
    if snapshot_artifact_id is None:
        raise WorkerStageError(
            "Missing issue_snapshot artifact for task run",
            failure_reason="missing_issue_snapshot",
            stage="understand_issue",
        )

    async def _invoke_with_checkpointer(saver: BaseCheckpointSaver[Any]) -> PipelineResult:
        compiled = build_investigation_graph(
            ctx,
            checkpointer=saver,
            stop_after_investigation=stop_after_investigation,
        )
        config: Any = {"configurable": {"thread_id": str(ctx.run_id)}}
        existing_state = await compiled.aget_state(config)
        if existing_state.values and existing_state.next:
            final_state = await compiled.ainvoke(None, config=config)
        else:
            initial_state: InvestigationState = {
                "task_id": str(ctx.task_id),
                "run_id": str(ctx.run_id),
                "issue_snapshot_artifact_id": snapshot_artifact_id,
                "candidate_paths": [],
                "needs_clarification_early": False,
                "out_of_scope_early": False,
                "verified_evidence_count": 0,
                "refine_attempts": 0,
                "plan_version": 1,
                "plan_repair_attempts": 0,
                "revision_round": 0,
                "plan_blocking_errors": [],
                "llm_calls": 0,
                "tokens_used": 0,
                "current_stage": "analyzing",
                "cancelled": False,
            }
            final_state = await compiled.ainvoke(initial_state, config=config)

        outcome = str(final_state.get("outcome") or "needs_clarification")
        if outcome == "out_of_scope":
            raise WorkerStageError(
                "Issue is outside supported MVP scope",
                failure_reason="unsupported_task",
                stage="out_of_scope",
            )
        if outcome == "needs_clarification":
            return PipelineResult(
                current_stage="needs_clarification",
                task_status=TaskStatus.ANALYZING,
                details={
                    "final_report_artifact_id": final_state.get("final_report_artifact_id"),
                    "llm_calls": final_state.get("llm_calls", 0),
                    "tokens_used": final_state.get("tokens_used", 0),
                    "commit_sha": final_state.get("commit_sha"),
                },
            )

        if not stop_after_investigation:
            post_state = await compiled.aget_state(config)
            if "__interrupt__" in final_state or bool(post_state.next):
                return PipelineResult(
                    current_stage="await_plan_approval",
                    task_status=TaskStatus.AWAITING_PLAN_APPROVAL,
                    details={
                        "final_report_artifact_id": final_state.get("final_report_artifact_id"),
                        "plan_artifact_id": final_state.get("plan_artifact_id"),
                        "plan_version": final_state.get("plan_version"),
                        "plan_hash": final_state.get("plan_hash"),
                        "llm_calls": final_state.get("llm_calls", 0),
                        "tokens_used": final_state.get("tokens_used", 0),
                        "commit_sha": final_state.get("commit_sha"),
                    },
                )
            if not final_state.get("plan_valid"):
                raise WorkerStageError(
                    "Implementation plan failed deterministic validation",
                    failure_reason="PLAN_INVALID",
                    stage="validate_plan",
                )
            return PipelineResult(
                current_stage="plan_validated",
                task_status=TaskStatus.ANALYZING,
                details={
                    "final_report_artifact_id": final_state.get("final_report_artifact_id"),
                    "plan_artifact_id": final_state.get("plan_artifact_id"),
                    "plan_version": final_state.get("plan_version"),
                    "plan_hash": final_state.get("plan_hash"),
                    "llm_calls": final_state.get("llm_calls", 0),
                    "tokens_used": final_state.get("tokens_used", 0),
                    "commit_sha": final_state.get("commit_sha"),
                },
            )

        return PipelineResult(
            current_stage="investigation_complete",
            task_status=TaskStatus.ANALYZING,
            details={
                "final_report_artifact_id": final_state.get("final_report_artifact_id"),
                "llm_calls": final_state.get("llm_calls", 0),
                "tokens_used": final_state.get("tokens_used", 0),
                "commit_sha": final_state.get("commit_sha"),
            },
        )

    if checkpointer is not None:
        return await _invoke_with_checkpointer(checkpointer)

    async with AsyncPostgresSaver.from_conn_string(ctx.settings.postgres_psycopg_dsn()) as pg_saver:
        await pg_saver.setup()
        return await _invoke_with_checkpointer(pg_saver)


async def resume_plan_approval_pipeline(
    ctx: WorkerExecutionContext,
    *,
    approval_id: UUID,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    on_before_node: Callable[[str], Awaitable[None]] | None = None,
    stop_after_plan: bool = False,
    stop_after_coding: bool = False,
    stop_after_tests: bool = False,
) -> PipelineResult:
    """Resume a checkpointed workflow paused at `await_plan_approval` (or mid-coding/testing)."""
    from worker.runner import PipelineResult, WorkerStageError

    async def _resume_with_checkpointer(saver: BaseCheckpointSaver[Any]) -> PipelineResult:
        compiled = build_investigation_graph(
            ctx,
            checkpointer=saver,
            on_before_node=on_before_node,
            stop_after_investigation=False,
            include_coding=not stop_after_plan,
            include_testing=not stop_after_plan and not stop_after_coding,
            include_verification=(
                not stop_after_plan and not stop_after_coding and not stop_after_tests
            ),
            include_publish=(
                not stop_after_plan and not stop_after_coding and not stop_after_tests
            ),
        )
        config: Any = {"configurable": {"thread_id": str(ctx.run_id)}}
        existing_state = await compiled.aget_state(config)

        # Manual retry from parked CREATING_PR (pr_retry_available) when graph reached END.
        if existing_state.values and not existing_state.next:
            async with ctx.session_factory() as session:
                appr_row = (
                    await session.execute(select(Approval).where(Approval.id == approval_id))
                ).scalar_one_or_none()
                task_row = (
                    await session.execute(select(Task).where(Task.id == ctx.task_id))
                ).scalar_one_or_none()
            if (
                appr_row is not None
                and appr_row.approval_type == "final_review"
                and appr_row.decision == "approved"
                and task_row is not None
                and task_row.status == TaskStatus.CREATING_PR
            ):
                from worker.runner import _build_github_client

                gh = ctx.github_write_client
                owns_gh = False
                if gh is None:
                    gh = _build_github_client(ctx.settings)
                    owns_gh = True
                try:
                    pub_state = await run_publish_sequence(
                        ctx,
                        cast(InvestigationState, dict(existing_state.values)),
                        github_client=gh,
                        sleep_fn=ctx.publish_sleep_fn,
                        on_before_node=on_before_node,
                    )
                finally:
                    if owns_gh:
                        await gh.aclose()
                if pub_state.get("current_stage") == "pr_created":
                    return PipelineResult(
                        current_stage="pr_created",
                        task_status=TaskStatus.COMPLETED,
                        details={
                            "approval_id": str(approval_id),
                            "pull_request_url": pub_state.get("pull_request_url"),
                        },
                    )
                return PipelineResult(
                    current_stage="pr_retry_available",
                    task_status=TaskStatus.CREATING_PR,
                    failure_reason=cast(str | None, pub_state.get("failure_reason")),
                    details={"approval_id": str(approval_id)},
                )

        if not existing_state.values or not existing_state.next:
            raise WorkerStageError(
                "No paused checkpoint found for plan approval resume",
                failure_reason="checkpoint_not_found",
                stage="await_plan_approval",
            )

        has_interrupt = any(bool(task_item.interrupts) for task_item in existing_state.tasks)
        invoke_input: Any = (
            Command(resume={"approval_id": str(approval_id)}) if has_interrupt else None
        )
        final_state = await compiled.ainvoke(invoke_input, config=config)
        post_state = await compiled.aget_state(config)
        if "__interrupt__" in final_state or bool(post_state.next):
            if final_state.get("verification_outcome") == "ready_for_review":
                return PipelineResult(
                    current_stage="ready_for_review",
                    task_status=TaskStatus.AWAITING_HUMAN_REVIEW,
                    details={
                        "approval_id": str(approval_id),
                        "plan_artifact_id": final_state.get("plan_artifact_id"),
                        "code_edits_artifact_id": final_state.get("code_edits_artifact_id"),
                        "code_diff_artifact_id": final_state.get("code_diff_artifact_id"),
                        "test_run_artifact_ids": final_state.get("test_run_artifact_ids"),
                        "test_outcome": final_state.get("test_outcome"),
                        "verification_outcome": final_state.get("verification_outcome"),
                        "verification_reasons": final_state.get("verification_reasons"),
                        "verification_result_hash": final_state.get("verification_result_hash"),
                    },
                )
            return PipelineResult(
                current_stage="await_plan_approval",
                task_status=TaskStatus.AWAITING_PLAN_APPROVAL,
                details={
                    "plan_artifact_id": final_state.get("plan_artifact_id"),
                    "plan_version": final_state.get("plan_version"),
                    "plan_hash": final_state.get("plan_hash"),
                    "revision_round": final_state.get("revision_round"),
                },
            )

        if final_state.get("plan_valid") is False:
            raise WorkerStageError(
                "Implementation plan failed deterministic validation",
                failure_reason="PLAN_INVALID",
                stage="validate_plan",
            )

        if final_state.get("current_stage") == "pr_created":
            return PipelineResult(
                current_stage="pr_created",
                task_status=TaskStatus.COMPLETED,
                details={
                    "approval_id": str(approval_id),
                    "pull_request_url": final_state.get("pull_request_url"),
                },
            )

        if final_state.get("current_stage") == "pr_retry_available":
            return PipelineResult(
                current_stage="pr_retry_available",
                task_status=TaskStatus.CREATING_PR,
                failure_reason=cast(str | None, final_state.get("failure_reason")),
                details={"approval_id": str(approval_id)},
            )

        if final_state.get("final_review_decision") == "rejected":
            return PipelineResult(
                current_stage="await_final_review",
                task_status=TaskStatus.CANCELLED,
                failure_reason="FINAL_REVIEW_REJECTED",
                details={"approval_id": str(approval_id)},
            )

        if final_state.get("current_stage") in {
            "aggregate_tests",
            "needs_human_review",
            "ready_for_review",
        }:
            stage_val = str(final_state["current_stage"])
            status_val = (
                TaskStatus.AWAITING_HUMAN_REVIEW
                if stage_val in {"needs_human_review", "ready_for_review"}
                else TaskStatus.TESTING
            )
            return PipelineResult(
                current_stage=cast(Any, stage_val),
                task_status=status_val,
                details={
                    "approval_id": str(approval_id),
                    "plan_artifact_id": final_state.get("plan_artifact_id"),
                    "code_edits_artifact_id": final_state.get("code_edits_artifact_id"),
                    "code_diff_artifact_id": final_state.get("code_diff_artifact_id"),
                    "test_run_artifact_ids": final_state.get("test_run_artifact_ids"),
                    "test_outcome": final_state.get("test_outcome"),
                    "verification_outcome": final_state.get("verification_outcome"),
                    "verification_reasons": final_state.get("verification_reasons"),
                },
            )

        if final_state.get("current_stage") == "coding_complete":
            return PipelineResult(
                current_stage="coding_complete",
                task_status=TaskStatus.CODING,
                details={
                    "approval_id": str(approval_id),
                    "plan_artifact_id": final_state.get("plan_artifact_id"),
                    "code_edits_artifact_id": final_state.get("code_edits_artifact_id"),
                    "code_diff_artifact_id": final_state.get("code_diff_artifact_id"),
                    "static_check_report_artifact_id": final_state.get(
                        "static_check_report_artifact_id"
                    ),
                    "static_checks_passed": final_state.get("static_checks_passed"),
                },
            )

        decision = final_state.get("approval_decision")
        if decision == "approved":
            return PipelineResult(
                current_stage="planning_approved",
                task_status=TaskStatus.PLANNING_APPROVED,
                details={
                    "approval_id": str(approval_id),
                    "plan_artifact_id": final_state.get("plan_artifact_id"),
                    "plan_version": final_state.get("plan_version"),
                    "plan_hash": final_state.get("plan_hash"),
                },
            )
        if decision == "rejected":
            return PipelineResult(
                current_stage="await_plan_approval",
                task_status=TaskStatus.CANCELLED,
                failure_reason="PLAN_REJECTED",
                details={
                    "approval_id": str(approval_id),
                    "plan_artifact_id": final_state.get("plan_artifact_id"),
                },
            )

        raise WorkerStageError(
            f"Unexpected resume state for approval {approval_id}",
            failure_reason="invalid_resume_state",
            stage="await_plan_approval",
        )

    if checkpointer is not None:
        return await _resume_with_checkpointer(checkpointer)

    async with AsyncPostgresSaver.from_conn_string(ctx.settings.postgres_psycopg_dsn()) as pg_saver:
        await pg_saver.setup()
        return await _resume_with_checkpointer(pg_saver)
