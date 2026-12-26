"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import type {
  AgentEvent,
  StageDurationItem,
  ToolExecutionRead,
} from "@/lib/api";

export type TimelineFilter = "all" | "errors" | "tools" | "llm";

const PAGE_SIZE = 50;

function readString(payload: Record<string, unknown>, key: string): string | null {
  const val = payload[key];
  return typeof val === "string" && val.length > 0 ? val : null;
}

function readNumber(payload: Record<string, unknown>, key: string): number | null {
  const val = payload[key];
  return typeof val === "number" && Number.isFinite(val) ? val : null;
}

function isErrorEvent(event: AgentEvent): boolean {
  const typeLower = event.event_type.toLowerCase();
  if (
    typeLower.includes("fail") ||
    typeLower.includes("error") ||
    typeLower.includes("rejected") ||
    typeLower.includes("expired") ||
    typeLower.includes("secret")
  ) {
    return true;
  }
  const outcome = readString(event.payload ?? {}, "outcome");
  return outcome === "error" || outcome === "failed";
}

function isToolEvent(event: AgentEvent): boolean {
  const typeLower = event.event_type.toLowerCase();
  return (
    typeLower.includes("tool") ||
    typeof event.payload?.tool_name === "string" ||
    typeof event.payload?.command === "string"
  );
}

function isLlmEvent(event: AgentEvent): boolean {
  return (
    event.event_type === "llm_call" ||
    event.event_type === "llm_rate_limit_wait"
  );
}

function deriveStageKey(event: AgentEvent, fallbackStage: string): string {
  const payload = event.payload ?? {};
  return (
    readString(payload, "to_stage") ??
    readString(payload, "stage") ??
    readString(payload, "node") ??
    fallbackStage
  );
}

function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) {
    return "";
  }
  if (ms < 1000) {
    return `${ms}ms`;
  }
  return `${(ms / 1000).toFixed(1)}s`;
}

export function TaskTimeline({
  events,
  executions,
  stageDurations,
}: {
  events: AgentEvent[];
  executions: ToolExecutionRead[];
  stageDurations?: StageDurationItem[];
}) {
  const [filter, setFilter] = useState<TimelineFilter>("all");
  const [followLive, setFollowLive] = useState<boolean>(false);
  const [visibleLimit, setVisibleLimit] = useState<number>(PAGE_SIZE);
  const [expandedIds, setExpandedIds] = useState<Set<string>>(() => new Set());
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const durationByStage = useMemo(() => {
    const map = new Map<string, number>();
    for (const item of stageDurations ?? []) {
      map.set(item.stage, item.duration_ms);
    }
    return map;
  }, [stageDurations]);

  const executionByTool = useMemo(() => {
    const map = new Map<string, ToolExecutionRead>();
    for (const ex of executions) {
      map.set(ex.id, ex);
      map.set(ex.tool_name, ex);
    }
    return map;
  }, [executions]);

  const filteredEvents = useMemo(() => {
    return events.filter((ev) => {
      if (filter === "errors") {
        return isErrorEvent(ev);
      }
      if (filter === "tools") {
        return isToolEvent(ev);
      }
      if (filter === "llm") {
        return isLlmEvent(ev);
      }
      return true;
    });
  }, [events, filter]);

  const paginatedEvents = useMemo(() => {
    if (filteredEvents.length <= visibleLimit) {
      return filteredEvents;
    }
    return filteredEvents.slice(filteredEvents.length - visibleLimit);
  }, [filteredEvents, visibleLimit]);

  const groupedStages = useMemo(() => {
    const groups: Array<{ stage: string; events: AgentEvent[] }> = [];
    let currentStage = "general";
    for (const ev of paginatedEvents) {
      const stage = deriveStageKey(ev, currentStage);
      currentStage = stage;
      const last = groups[groups.length - 1];
      if (!last || last.stage !== stage) {
        groups.push({ stage, events: [ev] });
      } else {
        last.events.push(ev);
      }
    }
    return groups;
  }, [paginatedEvents]);

  useEffect(() => {
    if (!followLive || !bottomRef.current) {
      return;
    }
    const prefersReduced =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    bottomRef.current.scrollIntoView({
      behavior: prefersReduced ? "auto" : "smooth",
      block: "end",
    });
  }, [followLive, paginatedEvents.length]);

  function toggleExpand(id: string) {
    setExpandedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  }

  const hiddenCount = Math.max(0, filteredEvents.length - paginatedEvents.length);

  return (
    <section
      aria-label="Task activity timeline"
      className="space-y-4 rounded-lg border border-zinc-800 bg-zinc-900/60 p-4 sm:p-6"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          {(
            [
              ["all", "All"],
              ["errors", "Errors only"],
              ["tools", "Tool calls"],
              ["llm", "LLM calls"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => {
                setFilter(key);
                setVisibleLimit(PAGE_SIZE);
              }}
              aria-pressed={filter === key}
              className={`rounded-md px-2.5 py-1 text-xs font-medium ${
                filter === key
                  ? "bg-sky-600 text-white"
                  : "border border-zinc-700 bg-zinc-950 text-zinc-300 hover:bg-zinc-800"
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-zinc-300">
          <input
            type="checkbox"
            checked={followLive}
            onChange={(e) => setFollowLive(e.target.checked)}
            className="h-3.5 w-3.5 rounded border-zinc-600 bg-zinc-900"
          />
          <span>Follow live</span>
        </label>
      </div>

      {hiddenCount > 0 && (
        <div className="flex items-center justify-between rounded border border-zinc-800 bg-zinc-950/70 px-3 py-2 text-xs text-zinc-400">
          <span>
            Showing latest {paginatedEvents.length} of {filteredEvents.length} events
          </span>
          <button
            type="button"
            onClick={() => setVisibleLimit((prev) => prev + PAGE_SIZE)}
            className="font-medium text-sky-400 hover:underline"
          >
            Load {Math.min(PAGE_SIZE, hiddenCount)} older events
          </button>
        </div>
      )}

      {groupedStages.length === 0 ? (
        <p className="text-sm text-zinc-400">No matching events recorded.</p>
      ) : (
        <div className="space-y-4">
          {groupedStages.map((group, groupIdx) => {
            const stageDur = durationByStage.get(group.stage);
            return (
              <div
                key={`${group.stage}-${groupIdx}`}
                className="space-y-2 rounded-lg border border-zinc-800 bg-zinc-950/50 p-3"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800/80 pb-2">
                  <span className="text-xs font-semibold uppercase tracking-wide text-zinc-300">
                    Stage: {group.stage.replaceAll("_", " ")}
                  </span>
                  {stageDur !== undefined && (
                    <span className="font-mono text-[11px] text-zinc-400">
                      Duration: {formatDuration(stageDur)}
                    </span>
                  )}
                </div>

                <ol className="space-y-2">
                  {group.events.map((event) => {
                    const payload = event.payload ?? {};
                    const expanded = expandedIds.has(event.id);
                    const model = readString(payload, "model");
                    const tokens = readNumber(payload, "total_tokens");
                    const latency = readNumber(payload, "latency_ms");
                    const waitSeconds = readNumber(payload, "wait_seconds");
                    const toolName = readString(payload, "tool_name");
                    const execId = readString(payload, "execution_id");
                    const matchedExec =
                      (execId ? executionByTool.get(execId) : undefined) ??
                      (toolName ? executionByTool.get(toolName) : undefined);

                    return (
                      <li
                        key={event.id}
                        className={`rounded border p-2.5 text-xs ${
                          isErrorEvent(event)
                            ? "border-rose-500/40 bg-rose-950/20"
                            : event.event_type === "llm_rate_limit_wait"
                              ? "border-amber-500/40 bg-amber-950/20"
                              : "border-zinc-800 bg-zinc-900/50"
                        }`}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-2">
                            <button
                              type="button"
                              aria-expanded={expanded}
                              onClick={() => toggleExpand(event.id)}
                              className="font-medium text-zinc-100 hover:underline"
                            >
                              {expanded ? "▾" : "▸"} {event.event_type}
                            </button>

                            {event.event_type === "llm_call" && model && (
                              <span className="inline-flex flex-wrap items-center gap-1.5 rounded-full bg-indigo-950/70 px-2 py-0.5 font-mono text-[11px] text-indigo-200">
                                <span>{model}</span>
                                {tokens !== null && (
                                  <span>· {tokens.toLocaleString()} tok</span>
                                )}
                                {latency !== null && <span>· {latency}ms</span>}
                              </span>
                            )}

                            {event.event_type === "llm_rate_limit_wait" &&
                              waitSeconds !== null && (
                                <span className="rounded-full bg-amber-950/70 px-2 py-0.5 text-[11px] text-amber-200">
                                  Waiting for rate limit ({waitSeconds}s)
                                </span>
                              )}

                            {toolName && (
                              <span className="rounded bg-zinc-800 px-2 py-0.5 font-mono text-[11px] text-zinc-200">
                                {toolName}
                              </span>
                            )}
                          </div>

                          <span className="font-mono text-[11px] text-zinc-400">
                            {event.seq ? `#${event.seq} · ` : ""}
                            {new Date(event.created_at).toLocaleTimeString()}
                          </span>
                        </div>

                        {expanded && (
                          <div className="mt-2 space-y-2 border-t border-zinc-800/80 pt-2">
                            <pre className="overflow-x-auto rounded bg-zinc-950 p-2 font-mono text-[11px] text-zinc-300 whitespace-pre-wrap break-words">
                              {JSON.stringify(payload, null, 2)}
                            </pre>
                            {matchedExec && (
                              <div className="space-y-1 rounded border border-zinc-800 bg-zinc-950 p-2">
                                <div className="flex flex-wrap gap-3 font-mono text-[11px] text-zinc-400">
                                  <span>Tool: {matchedExec.tool_name}</span>
                                  <span>
                                    Exit: {matchedExec.exit_code ?? "—"}
                                  </span>
                                  <span>
                                    Duration:{" "}
                                    {formatDuration(matchedExec.duration_ms) ||
                                      "—"}
                                  </span>
                                </div>
                                {matchedExec.stdout && (
                                  <pre className="max-h-32 overflow-auto font-mono text-[11px] text-zinc-200 whitespace-pre-wrap">
                                    {matchedExec.stdout.slice(0, 800)}
                                  </pre>
                                )}
                                {matchedExec.stderr && (
                                  <pre className="max-h-32 overflow-auto font-mono text-[11px] text-rose-300 whitespace-pre-wrap">
                                    {matchedExec.stderr.slice(0, 800)}
                                  </pre>
                                )}
                              </div>
                            )}
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ol>
              </div>
            );
          })}
        </div>
      )}
      <div ref={bottomRef} />
    </section>
  );
}
