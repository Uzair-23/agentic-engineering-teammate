"use client";

import type { TaskUsageResponse } from "@/lib/api";

function formatCost(cost: number | null | undefined): string {
  if (cost === null || cost === undefined) {
    return "Not configured";
  }
  return `$${cost.toFixed(4)}`;
}

function formatDuration(ms: number): string {
  if (ms < 1000) {
    return `${ms}ms`;
  }
  return `${(ms / 1000).toFixed(1)}s`;
}

export function TaskUsagePanel({ usage }: { usage: TaskUsageResponse | null }) {
  if (!usage) {
    return (
      <section className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-4 text-sm text-zinc-400">
        Usage metrics are not available yet.
      </section>
    );
  }

  return (
    <section
      aria-label="Token and cost usage"
      className="space-y-5 rounded-lg border border-zinc-800 bg-zinc-900/60 p-4 sm:p-6"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h2 className="text-base font-semibold text-zinc-100">
            LLM &amp; Stage Usage
          </h2>
          <p className="mt-1 text-xs text-zinc-400">
            Estimate at list price; shown as not configured when no price is set.
          </p>
        </div>
        <div className="rounded-md border border-zinc-800 bg-zinc-950 px-3 py-1.5 text-xs">
          <span className="text-zinc-400">Estimated cost: </span>
          <span className="font-mono font-semibold text-zinc-100">
            {formatCost(usage.estimated_cost_usd)}
          </span>
        </div>
      </div>

      <dl className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-5">
        <div className="rounded bg-zinc-950 p-3">
          <dt className="text-zinc-400">Calls</dt>
          <dd className="mt-1 font-mono text-sm font-semibold text-zinc-100">
            {usage.total_calls}
          </dd>
        </div>
        <div className="rounded bg-zinc-950 p-3">
          <dt className="text-zinc-400">Input tokens</dt>
          <dd className="mt-1 font-mono text-sm font-semibold text-zinc-100">
            {usage.input_tokens.toLocaleString()}
          </dd>
        </div>
        <div className="rounded bg-zinc-950 p-3">
          <dt className="text-zinc-400">Output tokens</dt>
          <dd className="mt-1 font-mono text-sm font-semibold text-zinc-100">
            {usage.output_tokens.toLocaleString()}
          </dd>
        </div>
        <div className="rounded bg-zinc-950 p-3">
          <dt className="text-zinc-400">Reasoning tokens</dt>
          <dd className="mt-1 font-mono text-sm font-semibold text-zinc-100">
            {usage.reasoning_tokens.toLocaleString()}
          </dd>
        </div>
        <div className="rounded bg-zinc-950 p-3">
          <dt className="text-zinc-400">Total latency</dt>
          <dd className="mt-1 font-mono text-sm font-semibold text-zinc-100">
            {formatDuration(usage.total_latency_ms)}
          </dd>
        </div>
      </dl>

      {/* Per-node breakdown: stacked cards on mobile, table on md+ */}
      <div className="space-y-2">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
          By node
        </h3>
        {usage.by_node.length === 0 ? (
          <p className="text-xs text-zinc-400">No LLM calls recorded.</p>
        ) : (
          <>
            <div className="space-y-2 md:hidden">
              {usage.by_node.map((row) => (
                <div
                  key={row.key}
                  className="rounded border border-zinc-800 bg-zinc-950 p-3 text-xs"
                >
                  <div className="font-mono font-semibold text-zinc-100">
                    {row.key}
                  </div>
                  <div className="mt-1 grid grid-cols-2 gap-1 text-zinc-400">
                    <span>Calls: {row.calls}</span>
                    <span>Tokens: {row.total_tokens.toLocaleString()}</span>
                    <span>Latency: {formatDuration(row.latency_ms)}</span>
                    <span>Cost: {formatCost(row.estimated_cost_usd)}</span>
                  </div>
                </div>
              ))}
            </div>
            <div className="hidden overflow-x-auto md:block">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-zinc-800 text-zinc-400">
                  <tr>
                    <th className="py-2 pr-3">Node</th>
                    <th className="py-2 pr-3">Calls</th>
                    <th className="py-2 pr-3">Input</th>
                    <th className="py-2 pr-3">Output</th>
                    <th className="py-2 pr-3">Reasoning</th>
                    <th className="py-2 pr-3">Latency</th>
                    <th className="py-2">Est. Cost</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-zinc-800">
                  {usage.by_node.map((row) => (
                    <tr key={row.key}>
                      <td className="py-2 pr-3 font-mono text-zinc-100">
                        {row.key}
                      </td>
                      <td className="py-2 pr-3 font-mono">{row.calls}</td>
                      <td className="py-2 pr-3 font-mono">
                        {row.input_tokens.toLocaleString()}
                      </td>
                      <td className="py-2 pr-3 font-mono">
                        {row.output_tokens.toLocaleString()}
                      </td>
                      <td className="py-2 pr-3 font-mono">
                        {row.reasoning_tokens.toLocaleString()}
                      </td>
                      <td className="py-2 pr-3 font-mono">
                        {formatDuration(row.latency_ms)}
                      </td>
                      <td className="py-2 font-mono">
                        {formatCost(row.estimated_cost_usd)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )}
      </div>

      {/* Per-model breakdown */}
      <div className="space-y-2">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
          By model
        </h3>
        {usage.by_model.length === 0 ? (
          <p className="text-xs text-zinc-400">No models recorded.</p>
        ) : (
          <>
            <div className="space-y-2 md:hidden">
              {usage.by_model.map((row) => (
                <div
                  key={row.key}
                  className="rounded border border-zinc-800 bg-zinc-950 p-3 text-xs"
                >
                  <div className="font-mono font-semibold text-zinc-100">
                    {row.key}
                  </div>
                  <div className="mt-1 grid grid-cols-2 gap-1 text-zinc-400">
                    <span>Calls: {row.calls}</span>
                    <span>Tokens: {row.total_tokens.toLocaleString()}</span>
                    <span>Latency: {formatDuration(row.latency_ms)}</span>
                    <span>Cost: {formatCost(row.estimated_cost_usd)}</span>
                  </div>
                </div>
              ))}
            </div>
            <div className="hidden overflow-x-auto md:block">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-zinc-800 text-zinc-400">
                  <tr>
                    <th className="py-2 pr-3">Model</th>
                    <th className="py-2 pr-3">Calls</th>
                    <th className="py-2 pr-3">Total Tokens</th>
                    <th className="py-2 pr-3">Latency</th>
                    <th className="py-2">Est. Cost</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-zinc-800">
                  {usage.by_model.map((row) => (
                    <tr key={row.key}>
                      <td className="py-2 pr-3 font-mono text-zinc-100">
                        {row.key}
                      </td>
                      <td className="py-2 pr-3 font-mono">{row.calls}</td>
                      <td className="py-2 pr-3 font-mono">
                        {row.total_tokens.toLocaleString()}
                      </td>
                      <td className="py-2 pr-3 font-mono">
                        {formatDuration(row.latency_ms)}
                      </td>
                      <td className="py-2 font-mono">
                        {formatCost(row.estimated_cost_usd)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )}
      </div>

      {/* Stage durations */}
      {usage.stage_durations.length > 0 && (
        <div className="space-y-2">
          <h3 className="text-xs font-semibold uppercase tracking-wide text-zinc-400">
            Duration per stage
          </h3>
          <div className="flex flex-wrap gap-2">
            {usage.stage_durations.map((s) => (
              <span
                key={s.stage}
                className="rounded border border-zinc-800 bg-zinc-950 px-2.5 py-1 font-mono text-xs text-zinc-300"
              >
                {s.stage}: {formatDuration(s.duration_ms)}
              </span>
            ))}
          </div>
        </div>
      )}
    </section>
  );
}
