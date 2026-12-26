"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type {
  EventEnvelope,
  TaskStateStreamPayload,
  UserSummaryStreamPayload,
} from "@/lib/api";

export type StreamConnectionMode = "live" | "reconnecting" | "polling" | "closed";

export interface UseEventStreamOptions {
  url: string | null;
  initialSeq?: number;
  maxRetriesBeforePoll?: number;
  pollIntervalMs?: number;
  baseBackoffMs?: number;
  maxBackoffMs?: number;
  onEnvelope?: (envelope: EventEnvelope) => void;
  onTaskState?: (state: TaskStateStreamPayload) => void;
  onUserSummary?: (summary: UserSummaryStreamPayload) => void;
  onEnd?: (payload: Record<string, unknown>) => void;
  onCatchUp?: (afterSeq: number) => Promise<EventEnvelope[] | void>;
  onPoll?: () => Promise<void>;
  eventSourceFactory?: (url: string) => EventSource;
}

export interface UseEventStreamResult {
  mode: StreamConnectionMode;
  modeLabel: "Live" | "Reconnecting..." | "Polling" | "Closed";
  events: EventEnvelope[];
  lastSeq: number;
  reconnectAttempts: number;
}

function defaultEventSourceFactory(url: string): EventSource {
  // Phase 9 auth note: Real authentication must use HTTP-only cookie sessions
  // with CSRF protection because EventSource cannot send custom headers.
  return new EventSource(url, { withCredentials: true });
}

function withAfterSeq(rawUrl: string, afterSeq: number): string {
  if (afterSeq <= 0) {
    return rawUrl;
  }
  const hasQuery = rawUrl.includes("?");
  const withoutExisting = rawUrl.replace(/([?&])after_seq=\d+&?/, "$1").replace(/[?&]$/, "");
  const sep = withoutExisting.includes("?") ? "&" : hasQuery ? "?" : "?";
  return `${withoutExisting}${sep}after_seq=${encodeURIComponent(String(afterSeq))}`;
}

export function useEventStream(options: UseEventStreamOptions): UseEventStreamResult {
  const {
    url,
    initialSeq = 0,
    maxRetriesBeforePoll = 3,
    pollIntervalMs = 10_000,
    baseBackoffMs = 1_000,
    maxBackoffMs = 15_000,
    onEnvelope,
    onTaskState,
    onUserSummary,
    onEnd,
    onCatchUp,
    onPoll,
    eventSourceFactory = defaultEventSourceFactory,
  } = options;

  const [mode, setMode] = useState<StreamConnectionMode>(url ? "reconnecting" : "closed");
  const [events, setEvents] = useState<EventEnvelope[]>([]);
  const [lastSeq, setLastSeq] = useState<number>(initialSeq);
  const [reconnectAttempts, setReconnectAttempts] = useState<number>(0);

  const seenSeqsRef = useRef<Set<number>>(new Set());
  const lastSeqRef = useRef<number>(initialSeq);
  const retriesRef = useRef<number>(0);
  const hasConnectedOnceRef = useRef<boolean>(false);
  const closedByEndRef = useRef<boolean>(false);

  const onEnvelopeRef = useRef(onEnvelope);
  const onTaskStateRef = useRef(onTaskState);
  const onUserSummaryRef = useRef(onUserSummary);
  const onEndRef = useRef(onEnd);
  const onCatchUpRef = useRef(onCatchUp);
  const onPollRef = useRef(onPoll);
  const factoryRef = useRef(eventSourceFactory);

  useEffect(() => {
    onEnvelopeRef.current = onEnvelope;
    onTaskStateRef.current = onTaskState;
    onUserSummaryRef.current = onUserSummary;
    onEndRef.current = onEnd;
    onCatchUpRef.current = onCatchUp;
    onPollRef.current = onPoll;
    factoryRef.current = eventSourceFactory;
  }, [
    onEnvelope,
    onTaskState,
    onUserSummary,
    onEnd,
    onCatchUp,
    onPoll,
    eventSourceFactory,
  ]);

  const mergeEnvelopes = useCallback((incoming: EventEnvelope[]) => {
    if (incoming.length === 0) {
      return;
    }
    const fresh: EventEnvelope[] = [];
    for (const item of incoming) {
      if (typeof item.seq !== "number" || seenSeqsRef.current.has(item.seq)) {
        continue;
      }
      seenSeqsRef.current.add(item.seq);
      if (item.seq > lastSeqRef.current) {
        lastSeqRef.current = item.seq;
      }
      fresh.push(item);
    }
    if (fresh.length === 0) {
      return;
    }
    setLastSeq(lastSeqRef.current);
    setEvents((prev) => {
      const merged = [...prev, ...fresh];
      merged.sort((a, b) => a.seq - b.seq);
      return merged;
    });
    for (const item of fresh) {
      onEnvelopeRef.current?.(item);
    }
  }, []);

  useEffect(() => {
    seenSeqsRef.current = new Set();
    lastSeqRef.current = initialSeq;
    retriesRef.current = 0;
    hasConnectedOnceRef.current = false;
    closedByEndRef.current = false;

    if (!url) {
      queueMicrotask(() => {
        setMode("closed");
      });
      return;
    }

    let unmounted = false;
    let currentSource: EventSource | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let pollTimer: ReturnType<typeof setInterval> | null = null;

    queueMicrotask(() => {
      if (!unmounted && seenSeqsRef.current.size === 0) {
        setEvents([]);
        setLastSeq(initialSeq);
        setReconnectAttempts(0);
        setMode("reconnecting");
      }
    });

    const clearTimers = () => {
      if (reconnectTimer !== null) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (pollTimer !== null) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    };

    const closeSource = () => {
      if (currentSource !== null) {
        currentSource.close();
        currentSource = null;
      }
    };

    const startPolling = () => {
      if (unmounted || closedByEndRef.current) {
        return;
      }
      closeSource();
      clearTimers();
      setMode("polling");
      const runPoll = () => {
        if (unmounted || closedByEndRef.current) {
          return;
        }
        if (onPollRef.current) {
          void onPollRef.current();
        } else if (onCatchUpRef.current) {
          void onCatchUpRef.current(lastSeqRef.current).then((rows) => {
            if (!unmounted && Array.isArray(rows)) {
              mergeEnvelopes(rows);
            }
          });
        }
      };
      runPoll();
      pollTimer = setInterval(runPoll, pollIntervalMs);
    };

    const connect = () => {
      if (unmounted || closedByEndRef.current) {
        return;
      }
      closeSource();
      const targetUrl = withAfterSeq(url, lastSeqRef.current);
      const source = factoryRef.current(targetUrl);
      currentSource = source;

      source.onopen = () => {
        if (unmounted || closedByEndRef.current) {
          return;
        }
        const isReconnect = hasConnectedOnceRef.current;
        hasConnectedOnceRef.current = true;
        retriesRef.current = 0;
        setReconnectAttempts(0);
        setMode("live");

        if (isReconnect && onCatchUpRef.current) {
          void onCatchUpRef.current(lastSeqRef.current).then((rows) => {
            if (!unmounted && Array.isArray(rows)) {
              mergeEnvelopes(rows);
            }
          });
        }
      };

      const handleEventFrame = (rawEvent: MessageEvent<string>) => {
        if (unmounted || closedByEndRef.current) {
          return;
        }
        if (rawEvent.lastEventId) {
          const parsedId = Number(rawEvent.lastEventId);
          if (Number.isInteger(parsedId) && parsedId > lastSeqRef.current) {
            lastSeqRef.current = parsedId;
            setLastSeq(parsedId);
          }
        }
        try {
          const parsed = JSON.parse(rawEvent.data) as Record<string, unknown>;
          if (
            typeof parsed.seq === "number" &&
            typeof parsed.id === "string" &&
            typeof parsed.type === "string"
          ) {
            mergeEnvelopes([parsed as unknown as EventEnvelope]);
          }
        } catch {
          // Ignore malformed event frames.
        }
      };

      source.onmessage = handleEventFrame;

      const knownTaskEventTypes = [
        "task_created",
        "task_queued",
        "node_transition",
        "llm_call",
        "llm_rate_limit_wait",
        "cancellation_requested",
        "plan_decision_recorded",
        "final_review_rejected",
        "final_review_decision_recorded",
        "pull_request_refreshed",
        "pr_retry_requested",
        "approval_expired",
        "repository_language_unknown",
      ];
      for (const evtType of knownTaskEventTypes) {
        source.addEventListener(evtType, (evt) =>
          handleEventFrame(evt as MessageEvent<string>),
        );
      }

      source.addEventListener("task_state", (evt) => {
        if (unmounted || closedByEndRef.current) {
          return;
        }
        try {
          const payload = JSON.parse(
            (evt as MessageEvent<string>).data,
          ) as TaskStateStreamPayload;
          onTaskStateRef.current?.(payload);
        } catch {
          // Ignore malformed state frame.
        }
      });

      source.addEventListener("task_summary", (evt) => {
        if (unmounted || closedByEndRef.current) {
          return;
        }
        try {
          const payload = JSON.parse(
            (evt as MessageEvent<string>).data,
          ) as UserSummaryStreamPayload;
          onUserSummaryRef.current?.(payload);
        } catch {
          // Ignore malformed summary frame.
        }
      });

      source.addEventListener("reconnect", () => {
        if (unmounted || closedByEndRef.current) {
          return;
        }
        closeSource();
        setMode("reconnecting");
        reconnectTimer = setTimeout(connect, 250);
      });

      source.addEventListener("end", (evt) => {
        if (unmounted) {
          return;
        }
        closedByEndRef.current = true;
        clearTimers();
        closeSource();
        setMode("closed");
        try {
          const payload = JSON.parse((evt as MessageEvent<string>).data) as Record<
            string,
            unknown
          >;
          onEndRef.current?.(payload);
        } catch {
          onEndRef.current?.({});
        }
      });

      source.onerror = () => {
        if (unmounted || closedByEndRef.current) {
          return;
        }
        closeSource();
        const nextAttempt = retriesRef.current + 1;
        retriesRef.current = nextAttempt;
        setReconnectAttempts(nextAttempt);

        if (nextAttempt >= maxRetriesBeforePoll) {
          startPolling();
          return;
        }

        setMode("reconnecting");
        const delay = Math.min(maxBackoffMs, baseBackoffMs * 2 ** (nextAttempt - 1));
        reconnectTimer = setTimeout(connect, delay);
      };
    };

    connect();

    return () => {
      unmounted = true;
      clearTimers();
      closeSource();
    };
  }, [
    url,
    initialSeq,
    maxRetriesBeforePoll,
    pollIntervalMs,
    baseBackoffMs,
    maxBackoffMs,
    mergeEnvelopes,
  ]);

  const modeLabel: UseEventStreamResult["modeLabel"] =
    mode === "live"
      ? "Live"
      : mode === "reconnecting"
        ? "Reconnecting..."
        : mode === "polling"
          ? "Polling"
          : "Closed";

  return {
    mode,
    modeLabel,
    events,
    lastSeq,
    reconnectAttempts,
  };
}
