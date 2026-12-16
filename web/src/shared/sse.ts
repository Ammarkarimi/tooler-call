// Live run events over Server-Sent Events, read with fetch() so the auth header
// can be sent. Reconnects with `after=<last index>` until the run is done.

import { ApiError, notifyUnauthorized, tokens } from "./api";
import type { RunMessage, RunSummary } from "./types";

export interface RunEventHandlers {
  onMessage?: (message: RunMessage) => void;
  onStatus?: (summary: RunSummary) => void;
  onDone?: (summary: RunSummary) => void;
  /** Connection problems; the stream keeps retrying unless stopped. */
  onError?: (error: Error) => void;
  /** Fired each time a connection opens (true) or drops (false). */
  onConnectionChange?: (connected: boolean) => void;
}

export interface RunEventOptions {
  /** Replay messages with index > after. Default -1 (everything). */
  after?: number;
}

/** Start streaming; returns a function that stops the stream. */
export function streamRunEvents(runId: string, handlers: RunEventHandlers, options: RunEventOptions = {}): () => void {
  let lastIndex = options.after ?? -1;
  let stopped = false;
  let finished = false;
  let controller: AbortController | null = null;
  let retryDelay = 1000;

  const dispatch = (event: string, data: string, id: string | null) => {
    if (!data) return;
    let payload: unknown;
    try {
      payload = JSON.parse(data);
    } catch {
      return;
    }
    if (event === "message") {
      const message = payload as RunMessage;
      const index = typeof message.index === "number" ? message.index : id ? Number(id) : lastIndex + 1;
      if (index <= lastIndex) return; // duplicate after a reconnect
      lastIndex = index;
      handlers.onMessage?.(message);
    } else if (event === "status") {
      handlers.onStatus?.(payload as RunSummary);
    } else if (event === "done") {
      finished = true;
      handlers.onDone?.(payload as RunSummary);
    }
  };

  const connect = async () => {
    while (!stopped && !finished) {
      controller = new AbortController();
      const headers: Record<string, string> = { Accept: "text/event-stream" };
      const token = tokens.current();
      if (token) headers.Authorization = `Bearer ${token}`;
      try {
        const response = await fetch(`/api/runs/${encodeURIComponent(runId)}/events?after=${lastIndex}`, {
          headers,
          signal: controller.signal,
        });
        if (!response.ok || !response.body) {
          const err = new Error(`Event stream failed (HTTP ${response.status})`);
          handlers.onError?.(err);
          if (response.status === 401) {
            notifyUnauthorized(new ApiError(401, "unauthorized", "Please sign in again."));
          }
          if (response.status === 401 || response.status === 403 || response.status === 404) return;
          throw err;
        }
        handlers.onConnectionChange?.(true);
        retryDelay = 1000;
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let event = "message";
        let data: string[] = [];
        let id: string | null = null;
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          let newline: number;
          while ((newline = buffer.indexOf("\n")) >= 0) {
            let line = buffer.slice(0, newline);
            buffer = buffer.slice(newline + 1);
            if (line.endsWith("\r")) line = line.slice(0, -1);
            if (line === "") {
              dispatch(event, data.join("\n"), id);
              event = "message";
              data = [];
              id = null;
            } else if (line.startsWith(":")) {
              // comment / keep-alive
            } else {
              const colon = line.indexOf(":");
              const field = colon >= 0 ? line.slice(0, colon) : line;
              let value2 = colon >= 0 ? line.slice(colon + 1) : "";
              if (value2.startsWith(" ")) value2 = value2.slice(1);
              if (field === "event") event = value2;
              else if (field === "data") data.push(value2);
              else if (field === "id") id = value2;
            }
          }
        }
        handlers.onConnectionChange?.(false);
      } catch (err) {
        if (stopped) return;
        handlers.onConnectionChange?.(false);
        if ((err as Error).name !== "AbortError") handlers.onError?.(err as Error);
      }
      if (stopped || finished) return;
      await new Promise((resolve) => setTimeout(resolve, retryDelay));
      retryDelay = Math.min(retryDelay * 2, 8000);
    }
  };

  void connect();
  return () => {
    stopped = true;
    controller?.abort();
  };
}
