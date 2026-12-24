import { useEffect, useRef, useState } from "react";
import { ArrowRight, ChevronDown, ChevronRight } from "lucide-react";
import { withToken } from "@shared/api";
import { prettyJson, truncate } from "@shared/format";
import { Markdown } from "@shared/Markdown";
import { KIND_LABELS, roleInfo } from "@shared/roles";
import type { RunMessage } from "@shared/types";
import { RoleAvatar } from "./RoleIcon";

function str(value: unknown): string {
  return typeof value === "string" ? value : value === undefined || value === null ? "" : String(value);
}

function firstLines(text: string, lines = 3, chars = 320): string {
  const cleaned = text.replace(/\*\*/g, "").trim();
  return truncate(cleaned.split("\n").filter((l) => l.trim()).slice(0, lines).join("\n"), chars);
}

function kindBadgeClass(m: RunMessage): string {
  if (m.kind === "error") return "badge badge-danger";
  if (m.kind === "cancelled") return "badge badge-warning";
  if (m.kind === "final_output" || m.kind === "direct_output") return "badge badge-success";
  return `badge badge-${m.team.toLowerCase()}`;
}

function Preview({ m }: { m: RunMessage }) {
  const tool = str(m.data.tool_name);
  switch (m.kind) {
    case "action":
      return (
        <div className="log-preview">
          {tool && <span className="tool-tag">{tool}</span>} {firstLines(str(m.data.sub_goal) || m.content, 2)}
        </div>
      );
    case "command":
      return (
        <div className="log-preview">
          {tool && <span className="tool-tag">{tool}</span>}
          <code className="log-code">{truncate(str(m.data.command) || m.content, 220)}</code>
        </div>
      );
    case "result":
      return (
        <div className="log-preview">
          {tool && <span className="tool-tag">{tool}</span>}
          <code className="log-code">{truncate(m.content.replace(/\s+/g, " "), 220)}</code>
        </div>
      );
    case "verification": {
      const conclusion = str(m.data.conclusion);
      return (
        <div className="log-preview">
          {conclusion && (
            <span className={conclusion === "STOP" ? "badge badge-success" : "badge badge-info"}>{conclusion}</span>
          )}{" "}
          {firstLines(str(m.data.analysis) || m.content, 2)}
        </div>
      );
    }
    case "routing": {
      const tools = Array.isArray(m.data.tools) ? m.data.tools.filter((t): t is string => typeof t === "string") : [];
      if (tools.length === 0) break;
      const from = typeof m.data.from === "number" ? m.data.from : null;
      return (
        <div className="log-preview">
          <span className="muted small">
            Shortlisted {tools.length}
            {from !== null ? ` of ${from}` : ""} tools:
          </span>{" "}
          {tools.map((t) => (
            <span key={t} className="tool-tag">
              {t}
            </span>
          ))}
          {str(m.data.reason) && <div className="faint small">{firstLines(str(m.data.reason), 2)}</div>}
        </div>
      );
    }
    case "error":
      return <div className="log-preview text-danger">{firstLines(m.content, 3)}</div>;
    default:
      break;
  }
  return <div className="log-preview">{firstLines(m.content, m.kind === "query" ? 4 : 3)}</div>;
}

function Full({ m }: { m: RunMessage }) {
  if (m.kind === "result") {
    return <pre className="code-block log-full-code">{prettyJson(m.content)}</pre>;
  }
  if (m.kind === "command") {
    const explanation = str(m.data.explanation) || str(m.data.analysis);
    return (
      <div className="stack-sm">
        <pre className="code-block log-full-code">{prettyJson(str(m.data.command) || m.content)}</pre>
        {explanation && <div className="muted small">{explanation}</div>}
      </div>
    );
  }
  return <Markdown className="log-markdown">{m.content}</Markdown>;
}

function Thumbs({ files }: { files: string[] }) {
  if (!files?.length) return null;
  return (
    <div className="log-files">
      {files.slice(0, 12).map((url) => (
        <a key={url} href={withToken(url)} target="_blank" rel="noreferrer" className="log-file" title="Open image">
          <img src={withToken(url)} alt="Tool output" loading="lazy" />
        </a>
      ))}
      {files.length > 12 && <span className="faint small">+{files.length - 12} more</span>}
    </div>
  );
}

function LogItem({ m, t0 }: { m: RunMessage; t0: number }) {
  const [open, setOpen] = useState(false);
  const sender = roleInfo(m.sender);
  const offset = t0 ? Math.max(0, m.timestamp - t0) : 0;
  return (
    <li className={`log-item log-${m.kind}`}>
      <RoleAvatar role={m.sender} />
      <div className="log-body">
        <button className="log-head" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
          <span className="log-route">
            <strong>{sender.name}</strong>
            <ArrowRight size={12} className="faint" aria-hidden />
            <span className="muted">{m.recipient}</span>
          </span>
          <span className={kindBadgeClass(m)}>{KIND_LABELS[m.kind] ?? m.kind}</span>
          <span className="spacer" />
          {m.step > 0 && <span className="faint small tabular">step {m.step}</span>}
          <span className="faint small tabular log-time">+{offset.toFixed(1)}s</span>
          {open ? <ChevronDown size={14} className="faint" aria-hidden /> : <ChevronRight size={14} className="faint" aria-hidden />}
        </button>
        {open ? <Full m={m} /> : <Preview m={m} />}
        <Thumbs files={m.files} />
      </div>
    </li>
  );
}

interface MessageLogProps {
  messages: RunMessage[];
  /** Keep the newest message in view while new ones arrive (unless the user scrolled up). */
  follow?: boolean;
  maxHeight?: number;
  emptyText?: string;
}

export function MessageLog({ messages, follow = false, maxHeight, emptyText = "No messages yet." }: MessageLogProps) {
  const box = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const t0 = messages[0]?.timestamp ?? 0;

  useEffect(() => {
    if (!follow || !box.current || !pinned.current) return;
    box.current.scrollTop = box.current.scrollHeight;
  }, [messages.length, follow]);

  return (
    <div
      ref={box}
      className="log-scroll"
      style={maxHeight ? { maxHeight } : undefined}
      onScroll={(e) => {
        const el = e.currentTarget;
        pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
      }}
    >
      {messages.length === 0 ? (
        <div className="log-empty muted">{emptyText}</div>
      ) : (
        <ol className="log" aria-label="Agent messages">
          {messages.map((m) => (
            <LogItem key={m.index} m={m} t0={t0} />
          ))}
        </ol>
      )}
    </div>
  );
}
