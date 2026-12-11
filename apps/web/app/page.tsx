"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import {
  getHealth,
  getReady,
  type HealthResponse,
  type ReadinessResult,
} from "@/lib/api";

interface StatusSnapshot {
  health: HealthResponse | null;
  ready: ReadinessResult | null;
  healthError: string | null;
  readyError: string | null;
}

export default function HomePage() {
  const [snapshot, setSnapshot] = useState<StatusSnapshot>({
    health: null,
    ready: null,
    healthError: null,
    readyError: null,
  });
  const [loading, setLoading] = useState<boolean>(true);
  const [refreshTick, setRefreshTick] = useState<number>(0);

  useEffect(() => {
    let active = true;

    async function loadStatus() {
      const [healthResult, readyResult] = await Promise.allSettled([
        getHealth(),
        getReady(),
      ]);

      if (!active) {
        return;
      }

      setSnapshot({
        health: healthResult.status === "fulfilled" ? healthResult.value : null,
        ready: readyResult.status === "fulfilled" ? readyResult.value : null,
        healthError:
          healthResult.status === "rejected"
            ? healthResult.reason instanceof Error
              ? healthResult.reason.message
              : "Failed to reach /health"
            : null,
        readyError:
          readyResult.status === "rejected"
            ? readyResult.reason instanceof Error
              ? readyResult.reason.message
              : "Failed to reach /ready"
            : null,
      });
      setLoading(false);
    }

    void loadStatus();
    return () => {
      active = false;
    };
  }, [refreshTick]);

  function handleRefresh() {
    setLoading(true);
    setRefreshTick((prev) => prev + 1);
  }

  const dependencyEntries = snapshot.ready
    ? Object.entries(snapshot.ready.data.checks)
    : [];

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">
            System Status
          </h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-zinc-400">
            Live liveness and dependency readiness from the FastAPI backend.
          </p>
        </div>
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={handleRefresh}
            disabled={loading}
            className="rounded-md border border-slate-300 dark:border-zinc-700 bg-white dark:bg-zinc-900 px-3 py-1.5 text-sm font-medium hover:bg-slate-50 dark:hover:bg-zinc-800 disabled:opacity-50"
          >
            {loading ? "Checking..." : "Refresh"}
          </button>
          <Link
            href="/tasks"
            className="rounded-md bg-slate-900 dark:bg-zinc-100 px-3 py-1.5 text-sm font-medium text-white dark:text-zinc-900 hover:opacity-90"
          >
            View Tasks
          </Link>
        </div>
      </div>

      {loading ? (
        <div className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-6 text-sm text-slate-600 dark:text-zinc-400">
          Checking API health and readiness...
        </div>
      ) : (
        <div className="grid gap-4 sm:grid-cols-2">
          <section className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-5">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-zinc-400">
                API Liveness (/health)
              </h2>
              {snapshot.health ? (
                <span className="rounded-full bg-emerald-100 dark:bg-emerald-950 px-2.5 py-0.5 text-xs font-medium text-emerald-800 dark:text-emerald-200">
                  {snapshot.health.status}
                </span>
              ) : (
                <span className="rounded-full bg-rose-100 dark:bg-rose-950 px-2.5 py-0.5 text-xs font-medium text-rose-800 dark:text-rose-200">
                  unreachable
                </span>
              )}
            </div>

            {snapshot.healthError ? (
              <p className="mt-3 text-sm text-rose-600 dark:text-rose-400">
                {snapshot.healthError}
              </p>
            ) : snapshot.health ? (
              <p className="mt-3 text-sm text-slate-700 dark:text-zinc-300">
                API process is responding normally.
              </p>
            ) : (
              <p className="mt-3 text-sm text-slate-500 dark:text-zinc-400">
                No liveness status available.
              </p>
            )}
          </section>

          <section className="rounded-lg border border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950 p-5">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-zinc-400">
                Readiness (/ready)
              </h2>
              {snapshot.ready ? (
                <span
                  className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${
                    snapshot.ready.httpStatus === 200
                      ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"
                      : "bg-rose-100 text-rose-800 dark:bg-rose-950 dark:text-rose-200"
                  }`}
                >
                  {snapshot.ready.data.status} (HTTP {snapshot.ready.httpStatus})
                </span>
              ) : (
                <span className="rounded-full bg-rose-100 dark:bg-rose-950 px-2.5 py-0.5 text-xs font-medium text-rose-800 dark:text-rose-200">
                  error
                </span>
              )}
            </div>

            {snapshot.readyError ? (
              <p className="mt-3 text-sm text-rose-600 dark:text-rose-400">
                {snapshot.readyError}
              </p>
            ) : dependencyEntries.length === 0 ? (
              <p className="mt-3 text-sm text-slate-500 dark:text-zinc-400">
                No dependency checks reported.
              </p>
            ) : (
              <dl className="mt-4 divide-y divide-slate-100 dark:divide-zinc-800 text-sm">
                {dependencyEntries.map(([name, state]) => (
                  <div
                    key={name}
                    className="flex items-center justify-between py-2 first:pt-0 last:pb-0"
                  >
                    <dt className="font-medium capitalize text-slate-700 dark:text-zinc-300">
                      {name}
                    </dt>
                    <dd
                      className={`font-mono text-xs font-semibold ${
                        state === "ok"
                          ? "text-emerald-700 dark:text-emerald-300"
                          : "text-rose-700 dark:text-rose-300"
                      }`}
                    >
                      {state}
                    </dd>
                  </div>
                ))}
              </dl>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
