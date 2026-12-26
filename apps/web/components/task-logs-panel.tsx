"use client";

import { useState } from "react";
import type { ToolExecutionRead } from "@/lib/api";

function isErrorLine(line: string): boolean {
  return /\b(error|exception|traceback|failed|fatal)\b/i.test(line);
}

export function TaskLogsPanel({
  executions,
}: {
  executions: ToolExecutionRead[];
}) {
  const [streamTabByExec, setStreamTabByExec] = useState<
    Record<string, "stdout" | "stderr">
  >({});
  const [copiedId, setCopiedId] = useState<string | null>(null);

  if (executions.length === 0) {
    return (
      <div className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-6 text-sm text-zinc-400">
        No tool execution logs recorded yet.
      </div>
    );
  }

  async function handleCopy(id: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(id);
      setTimeout(() => setCopiedId((prev) => (prev === id ? null : prev)), 2000);
    } catch {
      // Clipboard API may be unavailable in headless contexts.
    }
  }

  return (
    <div className="space-y-4">
      {executions.map((ex) => {
        const activeStream =
          streamTabByExec[ex.id] ?? (ex.stderr && !ex.stdout ? "stderr" : "stdout");
        const rawText = activeStream === "stderr" ? ex.stderr : ex.stdout;
        const lines = rawText ? rawText.split(/\r?\n/) : [];

        return (
          <section
            key={ex.id}
            className="space-y-3 rounded-lg border border-zinc-800 bg-zinc-900/60 p-4"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span className="font-mono font-semibold text-zinc-100">
                  {ex.tool_name}
                </span>
                {ex.command && (
                  <code className="rounded bg-zinc-950 px-2 py-0.5 font-mono text-[11px] text-zinc-300">
                    {ex.command}
                  </code>
                )}
                <span className="rounded bg-zinc-800 px-2 py-0.5 font-mono text-[11px] text-zinc-300">
                  Exit: {ex.exit_code ?? "—"}
                </span>
                {ex.output_truncated && (
                  <span className="rounded bg-amber-950/70 px-2 py-0.5 text-[11px] font-medium text-amber-200">
                    Output truncated
                  </span>
                )}
              </div>

              <div className="flex items-center gap-2">
                <div className="inline-flex rounded border border-zinc-700 bg-zinc-950 p-0.5 text-xs">
                  <button
                    type="button"
                    onClick={() =>
                      setStreamTabByExec((prev) => ({ ...prev, [ex.id]: "stdout" }))
                    }
                    className={`rounded px-2 py-0.5 ${
                      activeStream === "stdout"
                        ? "bg-zinc-800 font-semibold text-zinc-100"
                        : "text-zinc-400"
                    }`}
                  >
                    stdout
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      setStreamTabByExec((prev) => ({ ...prev, [ex.id]: "stderr" }))
                    }
                    className={`rounded px-2 py-0.5 ${
                      activeStream === "stderr"
                        ? "bg-zinc-800 font-semibold text-zinc-100"
                        : "text-zinc-400"
                    }`}
                  >
                    stderr
                  </button>
                </div>
                <button
                  type="button"
                  onClick={() => void handleCopy(ex.id, rawText)}
                  disabled={!rawText}
                  className="rounded border border-zinc-700 bg-zinc-950 px-2.5 py-1 text-xs text-zinc-200 hover:bg-zinc-800 disabled:opacity-40"
                >
                  {copiedId === ex.id ? "Copied" : "Copy"}
                </button>
              </div>
            </div>

            {lines.length === 0 ? (
              <p className="text-xs text-zinc-400">
                No {activeStream} output recorded.
              </p>
            ) : (
              <pre className="max-h-72 overflow-auto rounded border border-zinc-800 bg-zinc-950 p-3 font-mono text-xs whitespace-pre-wrap break-words">
                {lines.map((line, idx) => (
                  <span
                    key={idx}
                    className={`block ${
                      isErrorLine(line)
                        ? "bg-rose-950/50 text-rose-200"
                        : "text-zinc-200"
                    }`}
                  >
                    {line}
                  </span>
                ))}
              </pre>
            )}
          </section>
        );
      })}
    </div>
  );
}
