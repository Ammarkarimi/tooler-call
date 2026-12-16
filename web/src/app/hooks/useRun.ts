// Loads a run, then (while it is not finished) follows its event stream:
// messages are appended live (deduplicated by index), `status` events update the
// summary, and on `done` the full RunDetail is fetched again for the final outputs.

import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api } from "@shared/api";
import { streamRunEvents } from "@shared/sse";
import type { RunDetail, RunMessage, RunSummary } from "@shared/types";
import { useAppConfig } from "../context/AppContext";
import { isTerminal, lastIndexOf, mergeMessages } from "../lib/run";

export type StreamState = "idle" | "connecting" | "live" | "reconnecting";

export interface UseRunResult {
  run: RunDetail | null;
  error: ApiError | null;
  stream: StreamState;
  /** Index of the last message present when the page loaded (newer ones animate in). */
  initialLastIndex: number;
  reload: () => void;
  applySummary: (summary: RunSummary) => void;
}

export function useRun(id: string): UseRunResult {
  const { handleUnauthorized } = useAppConfig();
  const [run, setRun] = useState<RunDetail | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [stream, setStream] = useState<StreamState>("idle");
  const [attempt, setAttempt] = useState(0);
  const initialLastIndex = useRef(-1);

  const applySummary = useCallback((summary: RunSummary) => {
    setRun((prev) => (prev && prev.id === summary.id ? { ...prev, ...summary } : prev));
  }, []);

  useEffect(() => {
    let cancelled = false;
    let stop: (() => void) | null = null;
    let done = false;
    setRun(null);
    setError(null);
    setStream("idle");

    const refetch = async () => {
      try {
        const fresh = await api.getRun(id);
        if (cancelled) return;
        setRun((prev) => (prev ? { ...fresh, messages: mergeMessages(prev.messages, fresh.messages) } : fresh));
      } catch {
        /* keep what we have; the summary from `done` is already applied */
      }
    };

    const onMessage = (message: RunMessage) => {
      setRun((prev) => {
        if (!prev || prev.messages.some((m) => m.index === message.index)) return prev;
        return { ...prev, messages: mergeMessages(prev.messages, [message]), message_count: Math.max(prev.message_count, message.index + 1) };
      });
    };

    (async () => {
      try {
        const detail = await api.getRun(id);
        if (cancelled) return;
        initialLastIndex.current = lastIndexOf(detail.messages);
        setRun(detail);
        if (isTerminal(detail.status)) return;
        setStream("connecting");
        stop = streamRunEvents(
          id,
          {
            onMessage,
            onStatus: (summary) => !cancelled && applySummary(summary),
            onDone: (summary) => {
              if (cancelled) return;
              done = true;
              applySummary(summary);
              setStream("idle");
              void refetch();
            },
            onConnectionChange: (connected) => {
              if (cancelled || done) return;
              setStream(connected ? "live" : "reconnecting");
            },
            onError: (err) => {
              if (cancelled) return;
              if (/HTTP 401/.test(err.message)) handleUnauthorized();
              else if (/HTTP (403|404)/.test(err.message)) {
                // The stream gave up; fall back to a one-off refresh.
                setStream("idle");
                void refetch();
              }
            },
          },
          { after: lastIndexOf(detail.messages) },
        );
      } catch (err) {
        if (!cancelled) setError(err instanceof ApiError ? err : new ApiError(0, "network_error", String(err)));
      }
    })();

    return () => {
      cancelled = true;
      stop?.();
    };
  }, [id, attempt, applySummary, handleUnauthorized]);

  return {
    run,
    error,
    stream,
    initialLastIndex: initialLastIndex.current,
    reload: () => setAttempt((n) => n + 1),
    applySummary,
  };
}
