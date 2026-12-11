import type { TaskStatus } from "@/lib/api";

const STATUS_STYLES: Record<TaskStatus, string> = {
  CREATED: "bg-slate-100 text-slate-800 dark:bg-zinc-800 dark:text-zinc-200",
  QUEUED: "bg-sky-100 text-sky-800 dark:bg-sky-950 dark:text-sky-200",
  ANALYZING: "bg-indigo-100 text-indigo-800 dark:bg-indigo-950 dark:text-indigo-200",
  AWAITING_PLAN_APPROVAL:
    "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200",
  PLANNING_APPROVED:
    "bg-blue-100 text-blue-800 dark:bg-blue-950 dark:text-blue-200",
  CODING: "bg-indigo-100 text-indigo-800 dark:bg-indigo-950 dark:text-indigo-200",
  TESTING: "bg-indigo-100 text-indigo-800 dark:bg-indigo-950 dark:text-indigo-200",
  REVIEWING: "bg-indigo-100 text-indigo-800 dark:bg-indigo-950 dark:text-indigo-200",
  AWAITING_HUMAN_REVIEW:
    "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200",
  CREATING_PR: "bg-blue-100 text-blue-800 dark:bg-blue-950 dark:text-blue-200",
  COMPLETED:
    "bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200",
  FAILED: "bg-rose-100 text-rose-800 dark:bg-rose-950 dark:text-rose-200",
  CANCELLED: "bg-zinc-200 text-zinc-700 dark:bg-zinc-800 dark:text-zinc-400",
};

export function StatusBadge({ status }: { status: TaskStatus }) {
  return (
    <span
      className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-medium ${STATUS_STYLES[status]}`}
    >
      {status}
    </span>
  );
}
