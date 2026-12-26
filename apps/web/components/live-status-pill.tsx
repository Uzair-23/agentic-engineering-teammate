import type { StreamConnectionMode } from "@/lib/use-event-stream";

const MODE_STYLES: Record<StreamConnectionMode, string> = {
  live: "bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200",
  reconnecting: "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200",
  polling: "bg-sky-100 text-sky-800 dark:bg-sky-950 dark:text-sky-200",
  closed: "bg-zinc-200 text-zinc-700 dark:bg-zinc-800 dark:text-zinc-300",
};

const MODE_LABELS: Record<StreamConnectionMode, string> = {
  live: "Live",
  reconnecting: "Reconnecting...",
  polling: "Polling",
  closed: "Closed",
};

export function LiveStatusPill({ mode }: { mode: StreamConnectionMode }) {
  return (
    <span
      role="status"
      aria-live="polite"
      className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium ${MODE_STYLES[mode]}`}
    >
      <span
        aria-hidden="true"
        className={`h-2 w-2 rounded-full bg-current ${
          mode === "live" ? "motion-safe:animate-pulse" : ""
        }`}
      />
      <span>{MODE_LABELS[mode]}</span>
    </span>
  );
}
