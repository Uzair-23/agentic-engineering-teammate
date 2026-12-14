import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";
import "./globals.css";

export const metadata: Metadata = {
  title: "Agentic Engineering Teammate",
  description: "Dashboard for engineering tasks, readiness, and agent timelines",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" className="h-full antialiased">
      <body className="min-h-full flex flex-col">
        <header className="border-b border-slate-200 dark:border-zinc-800 bg-white dark:bg-zinc-950">
          <div className="mx-auto flex max-w-5xl items-center justify-between px-4 py-3 sm:px-6">
            <Link
              href="/"
              className="text-sm font-semibold tracking-tight text-slate-900 dark:text-zinc-100"
            >
              Agentic Engineering Teammate
            </Link>
            <nav className="flex items-center gap-4 text-sm font-medium text-slate-600 dark:text-zinc-400">
              <Link
                href="/"
                className="hover:text-slate-900 dark:hover:text-zinc-100"
              >
                Status
              </Link>
              <Link
                href="/repositories"
                className="hover:text-slate-900 dark:hover:text-zinc-100"
              >
                Repositories
              </Link>
              <Link
                href="/tasks"
                className="hover:text-slate-900 dark:hover:text-zinc-100"
              >
                Tasks
              </Link>
            </nav>
          </div>
        </header>
        <main className="mx-auto w-full max-w-5xl flex-1 px-4 py-8 sm:px-6">
          {children}
        </main>
      </body>
    </html>
  );
}
