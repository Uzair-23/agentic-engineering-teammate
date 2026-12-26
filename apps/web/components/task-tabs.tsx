"use client";

import { useRef, type KeyboardEvent } from "react";

export type TaskTabId =
  | "overview"
  | "timeline"
  | "evidence"
  | "plan"
  | "changes"
  | "tests-review"
  | "pull-request"
  | "logs"
  | "report";

export interface TaskTabDefinition {
  id: TaskTabId;
  label: string;
  badge?: string | number | null;
}

export const TASK_TAB_IDS: readonly TaskTabId[] = [
  "overview",
  "timeline",
  "evidence",
  "plan",
  "changes",
  "tests-review",
  "pull-request",
  "logs",
  "report",
];

export function parseTaskTabHash(hash: string | null | undefined): TaskTabId {
  if (!hash) {
    return "overview";
  }
  const normalized = hash.replace(/^#/, "").trim().toLowerCase();
  if ((TASK_TAB_IDS as readonly string[]).includes(normalized)) {
    return normalized as TaskTabId;
  }
  return "overview";
}

export function TaskTabs({
  tabs,
  activeTab,
  onSelectTab,
}: {
  tabs: TaskTabDefinition[];
  activeTab: TaskTabId;
  onSelectTab: (tabId: TaskTabId) => void;
}) {
  const buttonRefs = useRef<Array<HTMLButtonElement | null>>([]);

  function handleKeyDown(index: number, event: KeyboardEvent<HTMLButtonElement>) {
    let nextIndex: number | null = null;
    if (event.key === "ArrowRight") {
      nextIndex = (index + 1) % tabs.length;
    } else if (event.key === "ArrowLeft") {
      nextIndex = (index - 1 + tabs.length) % tabs.length;
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = tabs.length - 1;
    }

    if (nextIndex !== null) {
      event.preventDefault();
      const target = tabs[nextIndex];
      onSelectTab(target.id);
      buttonRefs.current[nextIndex]?.focus();
    }
  }

  return (
    <div className="border-b border-zinc-800">
      <div
        role="tablist"
        aria-label="Task sections"
        className="flex gap-1 overflow-x-auto pb-px"
      >
        {tabs.map((tab, index) => {
          const selected = tab.id === activeTab;
          return (
            <button
              key={tab.id}
              ref={(el) => {
                buttonRefs.current[index] = el;
              }}
              id={`tab-${tab.id}`}
              role="tab"
              type="button"
              aria-selected={selected}
              aria-controls={`tabpanel-${tab.id}`}
              tabIndex={selected ? 0 : -1}
              onClick={() => onSelectTab(tab.id)}
              onKeyDown={(e) => handleKeyDown(index, e)}
              className={`inline-flex shrink-0 items-center gap-1.5 border-b-2 px-3 py-2 text-xs font-medium whitespace-nowrap transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-500 ${
                selected
                  ? "border-sky-400 text-zinc-100"
                  : "border-transparent text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
              }`}
            >
              <span>{tab.label}</span>
              {tab.badge !== undefined && tab.badge !== null && (
                <span className="rounded-full bg-zinc-800 px-1.5 py-0.25 text-[10px] font-semibold text-zinc-300">
                  {tab.badge}
                </span>
              )}
            </button>
          );
        })}
      </div>
    </div>
  );
}
