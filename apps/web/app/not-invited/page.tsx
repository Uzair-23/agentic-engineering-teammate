import Link from "next/link";

export default function NotInvitedPage() {
  return (
    <div className="mx-auto max-w-md rounded-lg border border-slate-200 bg-white p-6 shadow-sm dark:border-zinc-800 dark:bg-zinc-900">
      <h1 className="text-xl font-semibold text-slate-900 dark:text-zinc-100">
        Access Restricted
      </h1>
      <p className="mt-2 text-sm text-slate-600 dark:text-zinc-400">
        Your GitHub account is not on the invite allowlist for this workspace. No session was
        created.
      </p>
      <p className="mt-2 text-sm text-slate-600 dark:text-zinc-400">
        Contact an administrator to add your GitHub login to{" "}
        <code className="rounded bg-slate-100 px-1 py-0.5 text-xs dark:bg-zinc-800">
          ALLOWED_GITHUB_LOGINS
        </code>
        .
      </p>
      <Link
        href="/login"
        className="mt-5 inline-flex items-center rounded-md border border-slate-300 px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 dark:border-zinc-700 dark:text-zinc-200 dark:hover:bg-zinc-800"
      >
        Back to sign in
      </Link>
    </div>
  );
}
