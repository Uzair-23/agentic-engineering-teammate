"use client";

import { useEffect, useState } from "react";
import type { Task } from "@/lib/api";

export type ActionBannerTargetTab = "plan" | "pull-request" | "evidence";

export interface ActionNeededInfo {
  title: string;
  description: string;
  buttonLabel: string;
  targetTab: ActionBannerTargetTab;
}

export function deriveActionNeeded(task: Task): ActionNeededInfo | null {
  if (task.status === "AWAITING_PLAN_APPROVAL") {
    return {
      title: "Plan approval needed",
      description:
        "Review the proposed implementation steps, files, and test commands before any code edits run.",
      buttonLabel: "Go to Plan",
      targetTab: "plan",
    };
  }
  if (task.status === "AWAITING_HUMAN_REVIEW") {
    if (task.current_stage === "ANALYZING") {
      return {
        title: "Clarification requested",
        description:
          "The investigation paused because key requirements are missing or ambiguous.",
        buttonLabel: "Go to Evidence",
        targetTab: "evidence",
      };
    }
    return {
      title: "Final review needed",
      description:
        "Inspect the diff, test results, and review findings before authorizing draft PR creation.",
      buttonLabel: "Go to Pull request",
      targetTab: "pull-request",
    };
  }
  if (
    task.status === "CREATING_PR" &&
    task.current_stage === "pr_retry_available"
  ) {
    return {
      title: "Pull request retry available",
      description:
        "Publishing the draft pull request encountered a retryable error. Your branch/commit state is preserved.",
      buttonLabel: "Go to Pull request",
      targetTab: "pull-request",
    };
  }
  return null;
}

function formatExpiryRemaining(expiresAt: string | null | undefined): string | null {
  if (!expiresAt) {
    return null;
  }
  const diffMs = new Date(expiresAt).getTime() - Date.now();
  if (Number.isNaN(diffMs)) {
    return null;
  }
  if (diffMs <= 0) {
    return "Expired";
  }
  const totalMinutes = Math.floor(diffMs / 60_000);
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return hours > 0 ? `${hours}h ${minutes}m remaining` : `${minutes}m remaining`;
}

export function ActionNeededBanner({
  task,
  expiresAt,
  onJumpToTab,
}: {
  task: Task;
  expiresAt?: string | null;
  onJumpToTab: (tab: ActionBannerTargetTab) => void;
}) {
  const [, setTick] = useState(0);
  const info = deriveActionNeeded(task);

  useEffect(() => {
    if (!info || !expiresAt) {
      return;
    }
    const timer = setInterval(() => {
      setTick((t) => t + 1);
    }, 30_000);
    return () => clearInterval(timer);
  }, [info, expiresAt]);

  if (!info) {
    return null;
  }

  const remaining = formatExpiryRemaining(expiresAt);

  return (
    <div
      role="region"
      aria-label="Action needed"
      className="flex flex-wrap items-center justify-between gap-4 rounded-lg border border-amber-400/60 bg-amber-950/35 px-4 py-3 text-amber-100"
    >
      <div className="space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <svg
            className="h-4 w-4 shrink-0 text-amber-300"
            viewBox="0 0 16 16"
            fill="none"
            aria-hidden="true"
          >
            <path
              d="M8 2.5L14 13H2L8 2.5Z"
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinejoin="round"
            />
            <path
              d="M8 6.5V9.25M8 11.25H8.01"
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinecap="round"
            />
          </svg>
          <span className="text-sm font-semibold">{info.title}</span>
          {remaining && (
            <span className="rounded bg-amber-900/60 px-2 py-0.5 text-xs font-medium text-amber-200">
              {remaining}
            </span>
          )}
        </div>
        <p className="text-xs text-amber-200/90">{info.description}</p>
      </div>
      <button
        type="button"
        onClick={() => onJumpToTab(info.targetTab)}
        className="rounded-md bg-amber-400 px-3 py-1.5 text-xs font-semibold text-zinc-950 hover:bg-amber-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
      >
        {info.buttonLabel}
      </button>
    </div>
  );
}
