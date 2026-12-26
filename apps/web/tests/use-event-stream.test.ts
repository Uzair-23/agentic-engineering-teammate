import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { EventEnvelope } from "@/lib/api";
import { useEventStream } from "@/lib/use-event-stream";

type Listener = (evt: MessageEvent<string>) => void;

class FakeEventSource {
  static instances: FakeEventSource[] = [];

  readonly url: string;
  closed = false;
  onopen: ((ev: Event) => unknown) | null = null;
  onmessage: ((ev: MessageEvent<string>) => unknown) | null = null;
  onerror: ((ev: Event) => unknown) | null = null;
  private listeners = new Map<string, Listener[]>();

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: EventListenerOrEventListenerObject): void {
    const fn: Listener =
      typeof listener === "function"
        ? (listener as Listener)
        : (e) => listener.handleEvent(e);
    const list = this.listeners.get(type) ?? [];
    list.push(fn);
    this.listeners.set(type, list);
  }

  removeEventListener(): void {}
  dispatchEvent(): boolean {
    return true;
  }

  close(): void {
    this.closed = true;
  }

  emitOpen(): void {
    this.onopen?.(new Event("open"));
  }

  emitError(): void {
    this.onerror?.(new Event("error"));
  }

  emitEvent(type: string, data: unknown, lastEventId?: string): void {
    const evt = new MessageEvent<string>(type, {
      data: JSON.stringify(data),
      lastEventId: lastEventId ?? "",
    });
    if (type === "message") {
      this.onmessage?.(evt);
    } else {
      for (const fn of this.listeners.get(type) ?? []) {
        fn(evt);
      }
    }
  }
}

function makeEnvelope(seq: number, type = "node_transition"): EventEnvelope {
  return {
    v: 1,
    seq,
    id: `evt-${seq}`,
    task_id: "task-1",
    run_id: "run-1",
    type,
    stage: "ANALYZING",
    status: "ANALYZING",
    ts: "2026-12-26T12:00:00Z",
    data: { seq },
  };
}

describe("useEventStream", () => {
  beforeEach(() => {
    FakeEventSource.instances = [];
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("dedupes by seq, orders out-of-order events, and closes on end", () => {
    const onEnd = vi.fn();
    const { result } = renderHook(() =>
      useEventStream({
        url: "http://localhost:8000/api/v1/tasks/task-1/stream",
        eventSourceFactory: (url) =>
          new FakeEventSource(url) as unknown as EventSource,
        onEnd,
      }),
    );

    expect(result.current.modeLabel).toBe("Reconnecting...");
    const src = FakeEventSource.instances[0];

    act(() => {
      src.emitOpen();
    });
    expect(result.current.modeLabel).toBe("Live");

    act(() => {
      // Out-of-order: seq 3 before seq 2, plus duplicate seq 3
      src.emitEvent("node_transition", makeEnvelope(3), "3");
      src.emitEvent("node_transition", makeEnvelope(2), "2");
      src.emitEvent("node_transition", makeEnvelope(3), "3");
    });

    expect(result.current.events.map((e) => e.seq)).toEqual([2, 3]);
    expect(result.current.lastSeq).toBe(3);

    act(() => {
      src.emitEvent("end", { status: "COMPLETED", last_seq: 3 });
    });

    expect(result.current.modeLabel).toBe("Closed");
    expect(src.closed).toBe(true);
    expect(onEnd).toHaveBeenCalledTimes(1);
  });

  it("reconnects with backoff, runs catch-up fetch, and falls back to 10s polling", async () => {
    const onCatchUp = vi.fn(async () => [makeEnvelope(2)]);
    const onPoll = vi.fn(async () => {});

    const { result, unmount } = renderHook(() =>
      useEventStream({
        url: "http://localhost:8000/api/v1/tasks/task-1/stream",
        maxRetriesBeforePoll: 2,
        pollIntervalMs: 10_000,
        baseBackoffMs: 1_000,
        onCatchUp,
        onPoll,
        eventSourceFactory: (url) =>
          new FakeEventSource(url) as unknown as EventSource,
      }),
    );

    const src1 = FakeEventSource.instances[0];
    act(() => {
      src1.emitOpen();
      src1.emitEvent("node_transition", makeEnvelope(1), "1");
      src1.emitError();
    });

    expect(src1.closed).toBe(true);
    expect(result.current.modeLabel).toBe("Reconnecting...");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });

    expect(FakeEventSource.instances).toHaveLength(2);
    const src2 = FakeEventSource.instances[1];
    expect(src2.url).toContain("after_seq=1");

    await act(async () => {
      src2.emitOpen();
      await Promise.resolve();
    });

    expect(onCatchUp).toHaveBeenCalledWith(1);
    expect(result.current.events.map((e) => e.seq)).toEqual([1, 2]);

    // Trigger 2 consecutive errors -> switch to 10s Polling
    act(() => {
      src2.emitError();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    const src3 = FakeEventSource.instances[2];
    act(() => {
      src3.emitError();
    });

    expect(result.current.modeLabel).toBe("Polling");
    expect(onPoll).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(onPoll).toHaveBeenCalledTimes(2);

    // Cleanup on unmount stops polling and closes source
    unmount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(onPoll).toHaveBeenCalledTimes(2);
  });
});
