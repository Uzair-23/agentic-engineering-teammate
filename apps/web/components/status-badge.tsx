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

const STATUS_LABELS: Record<TaskStatus, string> = {
  CREATED: "Created",
  QUEUED: "Queued",
  ANALYZING: "Analyzing",
  AWAITING_PLAN_APPROVAL: "Awaiting Plan Approval",
  PLANNING_APPROVED: "Plan Approved",
  CODING: "Coding",
  TESTING: "Testing",
  REVIEWING: "Reviewing",
  AWAITING_HUMAN_REVIEW: "Awaiting Human Review",
  CREATING_PR: "Creating PR",
  COMPLETED: "Completed",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
};

function StatusIcon({ status }: { status: TaskStatus }) {
  switch (status) {
    case "COMPLETED":
      return (
        <svg className="h-3.5 w-3.5 shrink-0" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M3.5 8.5L6.5 11.5L12.5 4.5"
            stroke="currentColor"
            strokeWidth="1.75"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
    case "FAILED":
      return (
        <svg className="h-3.5 w-3.5 shrink-0" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M4.5 4.5L11.5 11.5M11.5 4.5L4.5 11.5"
            stroke="currentColor"
            strokeWidth="1.75"
            strokeLinecap="round"
          />
        </svg>
      );
    case "CANCELLED":
      return (
        <svg className="h-3.5 w-3.5 shrink-0" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <circle cx="8" cy="8" r="5.5" stroke="currentColor" strokeWidth="1.5" />
          <path d="M5 8H11" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
        </svg>
      );
    case "AWAITING_PLAN_APPROVAL":
    case "AWAITING_HUMAN_REVIEW":
      return (
        <svg className="h-3.5 w-3.5 shrink-0" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <circle cx="8" cy="8" r="5.5" stroke="currentColor" strokeWidth="1.5" />
          <path d="M8 5V8.5L10.5 10" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
        </svg>
      );
    default:
      return (
        <svg className="h-3.5 w-3.5 shrink-0" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <circle cx="8" cy="8" r="5.5" stroke="currentColor" strokeWidth="1.5" strokeDasharray="3 2" />
          <circle cx="8" cy="8" r="1.75" fill="currentColor" />
        </svg>
      );
  }
}

export function StatusBadge({ status }: { status: TaskStatus }) {
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium ${STATUS_STYLES[status]}`}
    >
      <StatusIcon status={status} />
      <span>{STATUS_LABELS[status] ?? status}</span>
    </span>
  );
}
