"use client";

import { useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { getGithubLoginUrl } from "@/lib/api";

function LoginContent() {
  const params = useSearchParams();
  const reason = params.get("reason");
  const error = params.get("error");

  return (
    <div className="mx-auto max-w-md rounded-lg border border-slate-200 bg-white p-6 shadow-sm dark:border-zinc-800 dark:bg-zinc-900">
      <h1 className="text-xl font-semibold text-slate-900 dark:text-zinc-100">
        Sign in
      </h1>
      <p className="mt-2 text-sm text-slate-600 dark:text-zinc-400">
        Authenticate with your GitHub account to access the Agentic Software Engineering Teammate.
      </p>
      {reason === "session_expired" && (
        <p className="mt-3 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800 dark:border-amber-900/50 dark:bg-amber-950/30 dark:text-amber-200">
          Your session expired or was revoked. Please sign in again.
        </p>
      )}
      {error && (
        <p className="mt-3 rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700 dark:border-red-900/50 dark:bg-red-950/30 dark:text-red-300">
          Authentication could not be completed ({error}).
        </p>
      )}
      <a
        href={getGithubLoginUrl()}
        className="mt-5 inline-flex w-full items-center justify-center rounded-md bg-slate-900 px-4 py-2.5 text-sm font-medium text-white hover:bg-slate-800 dark:bg-zinc-100 dark:text-zinc-900 dark:hover:bg-zinc-200"
      >
        Sign in with GitHub
      </a>
    </div>
  );
}

export default function LoginPage() {
  return (
    <Suspense fallback={<div className="p-6 text-sm text-slate-500">Loading...</div>}>
      <LoginContent />
    </Suspense>
  );
}
