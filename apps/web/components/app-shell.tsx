"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useCallback, useEffect, useState, type ReactNode } from "react";
import { getDashboardSummary, getUserStreamUrl, logout } from "@/lib/api";
import { useEventStream } from "@/lib/use-event-stream";

const BASE_TITLE = "Agentic Teammate";

export function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const [attentionCount, setAttentionCount] = useState<number>(0);

  const handleLogout = useCallback(async () => {
    try {
      await logout();
    } catch {
      // Redirect even if session already expired.
    }
    if (typeof window !== "undefined") {
      window.location.assign("/login");
    }
  }, []);

  const refreshAttentionCount = useCallback(async () => {
    try {
      const summary = await getDashboardSummary();
      setAttentionCount(summary.attention_tasks.length);
    } catch {
      // Non-fatal in shell header; individual pages surface API errors.
    }
  }, []);

  useEffect(() => {
    let active = true;
    async function init() {
      try {
        const summary = await getDashboardSummary();
        if (active) {
          setAttentionCount(summary.attention_tasks.length);
        }
      } catch {
        // Non-fatal in shell header; individual pages surface API errors.
      }
    }
    void init();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (typeof document !== "undefined") {
      document.title =
        attentionCount > 0 ? `(${attentionCount}) ${BASE_TITLE}` : BASE_TITLE;
    }
  }, [attentionCount]);

  useEventStream({
    url: (() => {
      try {
        return getUserStreamUrl();
      } catch {
        return null;
      }
    })(),
    onUserSummary: () => {
      void refreshAttentionCount();
    },
    onPoll: refreshAttentionCount,
  });

  const navItems = [
    { href: "/", label: "Dashboard" },
    { href: "/repositories", label: "Repositories" },
    { href: "/tasks", label: "Tasks" },
  ];

  return (
    <div className="min-h-full flex flex-col">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:left-3 focus:top-3 focus:z-50 focus:rounded-md focus:bg-slate-900 focus:px-3 focus:py-2 focus:text-xs focus:font-semibold focus:text-white focus:outline-none focus:ring-2 focus:ring-sky-500"
      >
        Skip to main content
      </a>
      <header className="border-b border-slate-200 bg-white dark:border-zinc-800 dark:bg-zinc-950">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
          <div className="flex items-center gap-3 min-w-0">
            <Link
              href="/"
              className="truncate text-sm font-semibold tracking-tight text-slate-900 dark:text-zinc-100 rounded focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-600"
            >
              Agentic Engineering Teammate
            </Link>
            <Link
              href="/tasks?status_group=waiting_for_me"
              aria-label={`Needs your attention: ${attentionCount}`}
              className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-600 ${
                attentionCount > 0
                  ? "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200"
                  : "bg-slate-100 text-slate-700 dark:bg-zinc-800 dark:text-zinc-300"
              }`}
            >
              <svg
                className="h-3.5 w-3.5 shrink-0"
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
              <span>Needs your attention</span>
              <span className="rounded-full bg-white/80 px-1.5 py-0.25 text-[11px] font-bold dark:bg-zinc-900">
                {attentionCount}
              </span>
            </Link>
          </div>
          <nav
            aria-label="Primary navigation"
            className="flex flex-wrap items-center gap-3 text-sm font-medium text-slate-600 dark:text-zinc-400"
          >
            {navItems.map((item) => {
              const active =
                item.href === "/"
                  ? pathname === "/"
                  : pathname.startsWith(item.href);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  aria-current={active ? "page" : undefined}
                  className={`rounded px-2 py-1 transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-600 ${
                    active
                      ? "bg-slate-100 text-slate-900 dark:bg-zinc-800 dark:text-zinc-100"
                      : "hover:text-slate-900 dark:hover:text-zinc-100"
                  }`}
                >
                  {item.label}
                </Link>
              );
            })}
            <button
              type="button"
              onClick={() => void handleLogout()}
              className="rounded border border-slate-200 px-2 py-1 text-xs font-medium text-slate-600 hover:bg-slate-100 dark:border-zinc-700 dark:text-zinc-300 dark:hover:bg-zinc-800"
            >
              Sign out
            </button>
          </nav>
        </div>
      </header>
      <main
        id="main-content"
        tabIndex={-1}
        className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6"
      >
        {children}
      </main>
    </div>
  );
}
