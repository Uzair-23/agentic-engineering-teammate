"use client";

import { useEffect, useState } from "react";
import { getFailureReasons, type FailureReasonInfo } from "@/lib/api";

let cachedCatalogPromise: Promise<Map<string, FailureReasonInfo>> | null = null;

function loadFailureCatalog(): Promise<Map<string, FailureReasonInfo>> {
  if (cachedCatalogPromise === null) {
    cachedCatalogPromise = getFailureReasons().then((res) => {
      const map = new Map<string, FailureReasonInfo>();
      for (const item of res.items) {
        map.set(item.code, item);
      }
      return map;
    });
  }
  return cachedCatalogPromise;
}

export function FailureExplanation({
  code,
  catalog,
}: {
  code: string | null | undefined;
  catalog?: Record<string, FailureReasonInfo>;
}) {
  const [fetchedEntry, setFetchedEntry] = useState<FailureReasonInfo | null>(null);
  const [fetchedLoaded, setFetchedLoaded] = useState<boolean>(false);

  useEffect(() => {
    if (!code) {
      return;
    }
    if (catalog) {
      if (!catalog[code]) {
        console.warn("Unknown failure_reason code:", code);
      }
      return;
    }
    let active = true;
    void loadFailureCatalog()
      .then((map) => {
        if (!active) {
          return;
        }
        const match = map.get(code) ?? null;
        if (!match) {
          console.warn("Unknown failure_reason code:", code);
        }
        setFetchedEntry(match);
        setFetchedLoaded(true);
      })
      .catch((err) => {
        if (active) {
          console.warn("Failed to load failure catalog:", err);
          setFetchedLoaded(true);
        }
      });
    return () => {
      active = false;
    };
  }, [code, catalog]);

  if (!code) {
    return null;
  }

  const loaded = catalog ? true : fetchedLoaded;
  const entry = catalog ? (catalog[code] ?? null) : fetchedEntry;

  if (!loaded) {
    return (
      <div className="rounded-md border border-rose-200 bg-rose-50/70 p-3 text-xs text-rose-900 dark:border-rose-900 dark:bg-rose-950/30 dark:text-rose-200">
        Loading failure details for {code}...
      </div>
    );
  }

  if (!entry) {
    return (
      <div className="rounded-md border border-rose-200 bg-rose-50/70 p-3 text-xs text-rose-900 dark:border-rose-900 dark:bg-rose-950/30 dark:text-rose-200">
        <p className="font-semibold">Task Failed ({code})</p>
        <p className="mt-1">
          An unexpected failure occurred. Review the task timeline and logs for details.
        </p>
      </div>
    );
  }

  return (
    <div className="rounded-md border border-rose-200 bg-rose-50/70 p-3 text-xs text-rose-950 dark:border-rose-900 dark:bg-rose-950/30 dark:text-rose-100">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-semibold">{entry.title}</span>
        <span className="inline-flex items-center gap-1 rounded-full bg-white/80 px-2 py-0.5 text-[11px] font-medium text-rose-900 dark:bg-zinc-900 dark:text-rose-200">
          <span aria-hidden="true">{entry.retryable ? "↻" : "✕"}</span>
          <span>{entry.retryable ? "Retryable" : "Not retryable"}</span>
        </span>
      </div>
      <p className="mt-1 text-rose-900 dark:text-rose-200">
        {entry.plain_language_explanation}
      </p>
      <p className="mt-1.5 font-medium">
        Next action ({entry.who_can_act}): {entry.recommended_next_action}
      </p>
    </div>
  );
}
