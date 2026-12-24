import { ArrowDown, LoaderCircle } from "lucide-react";
import { useMemo } from "react";
import { KIND_LABELS, roleInfo } from "@shared/roles";
import type { RunDetail, RunMessage } from "@shared/types";
import { useStickToBottom } from "../../hooks/useStickToBottom";
import { formatOffset, groupMessages, isActive, nextRole, type MessageGroup } from "../../lib/run";
import { teamClass } from "../../lib/roles";
import { RoleAvatar, TeamBadge, ToolChip } from "../ui";
import { MessageBody, type OpenImages } from "./MessageBody";

const THINKING: Record<string, string> = {
  "Query Analyzer": "is reading the question and making a plan",
  "Tool Router": "is shortlisting the tools that fit the question",
  "Action Predictor": "is choosing the next step",
  "Command Generator": "is writing the tool call",
  "Command Executor": "is running the tool",
  "Context Verifier": "is checking the evidence",
  "Solution Summarizer": "is writing the answer",
};

function timeLabel(ts: number): string {
  return new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function ChatMessage({
  message,
  run,
  startTs,
  animate,
  openImages,
}: {
  message: RunMessage;
  run: RunDetail;
  startTs: number;
  animate: boolean;
  openImages: OpenImages;
}) {
  const info = roleInfo(message.sender);
  const team = message.team ?? info.team;
  const kindLabel = KIND_LABELS[message.kind] ?? message.kind;
  return (
    <li className={`msg ${teamClass(team)} msg-kind-${message.kind} ${animate ? "msg-enter" : ""}`} aria-label={`${message.sender} to ${message.recipient}: ${kindLabel}`}>
      <div className="msg-avatar">
        <RoleAvatar role={message.sender} size={34} />
      </div>
      <div className="msg-main">
        <div className="msg-head">
          <span className="msg-sender">{message.sender}</span>
          {team !== "User" && team !== message.sender && <TeamBadge team={team} />}
          <span className="msg-to" title={`Addressed to ${message.recipient}`}>
            <span aria-hidden="true">→</span> {message.recipient}
          </span>
          <span className="msg-head-right">
            <span className={`msg-kind msg-kind-label-${message.kind}`}>{kindLabel}</span>
            <time className="msg-time" dateTime={new Date(message.timestamp * 1000).toISOString()} title={timeLabel(message.timestamp)}>
              {formatOffset(message.timestamp - startTs)}
            </time>
          </span>
        </div>
        <div className="msg-bubble">
          <MessageBody message={message} run={run} openImages={openImages} />
        </div>
      </div>
    </li>
  );
}

function StepDivider({ group, startTs, nextTs }: { group: MessageGroup; startTs: number; nextTs: number | null }) {
  const first = group.messages[0];
  const duration = nextTs !== null ? nextTs - first.timestamp : null;
  return (
    <li className={`step-divider step-divider-${group.kind}`} role="separator" aria-label={group.label}>
      <span className="step-divider-line" />
      <span className="step-divider-label">
        <span className="step-divider-title">{group.label}</span>
        {group.tool && <ToolChip name={group.tool} size="sm" />}
        <span className="step-divider-time faint">
          {formatOffset(first.timestamp - startTs)}
          {duration !== null && duration > 0 ? ` · ${duration < 60 ? `${duration.toFixed(1)}s` : `${Math.round(duration / 60)}m`}` : ""}
        </span>
      </span>
      <span className="step-divider-line" />
    </li>
  );
}

function Typing({ role }: { role: string }) {
  return (
    <li className={`msg msg-typing ${teamClass(roleInfo(role).team)}`} aria-hidden="true">
      <div className="msg-avatar">
        <RoleAvatar role={role} size={34} pulse />
      </div>
      <div className="msg-main">
        <div className="typing-bubble">
          <span className="typing-text">
            <strong>{role}</strong> {THINKING[role] ?? "is working"}
          </span>
          <span className="typing-dots">
            <span />
            <span />
            <span />
          </span>
        </div>
      </div>
    </li>
  );
}

export function TeamChat({ run, initialLastIndex, openImages }: { run: RunDetail; initialLastIndex: number; openImages: OpenImages }) {
  const messages = run.messages;
  const groups = useMemo(() => groupMessages(messages), [messages]);
  const active = isActive(run.status);
  const next = nextRole(run.status, messages, run.max_steps);
  const { endRef, unseen, showJump, scrollToEnd } = useStickToBottom(messages.length, next, active);
  const startTs = messages[0]?.timestamp ?? 0;
  const latest = messages[messages.length - 1];

  return (
    <section className="chat" aria-labelledby="chat-title">
      <div className="chat-head">
        <h2 id="chat-title" className="chat-title">
          Team conversation
        </h2>
        <span className="faint chat-count">
          {messages.length} message{messages.length === 1 ? "" : "s"}
        </span>
      </div>

      {messages.length === 0 ? (
        <div className="chat-empty">
          <LoaderCircle size={18} className="spin" aria-hidden="true" />
          {run.status === "queued" ? "Waiting for a free worker — the agents start as soon as one is available." : "The agents are getting started…"}
        </div>
      ) : (
        <ol className="chat-list">
          {groups.map((group, gi) => {
            const nextGroup = groups[gi + 1];
            const nextTs = nextGroup ? nextGroup.messages[0].timestamp : null;
            return [
              <StepDivider key={`d-${group.key}`} group={group} startTs={startTs} nextTs={nextTs} />,
              ...group.messages.map((m) => (
                <ChatMessage
                  key={m.index}
                  message={m}
                  run={run}
                  startTs={startTs}
                  animate={m.index > initialLastIndex}
                  openImages={openImages}
                />
              )),
            ];
          })}
          {next && <Typing role={next} />}
        </ol>
      )}

      {/* Screen readers: announce each new message briefly instead of reading whole tool outputs. */}
      <div className="sr-only" aria-live="polite" aria-atomic="true">
        {latest && latest.index > initialLastIndex
          ? `${latest.sender} to ${latest.recipient}: ${KIND_LABELS[latest.kind] ?? latest.kind}`
          : ""}
      </div>

      <div ref={endRef} className="chat-end" />
      {showJump && (
        <div className="jump-wrap">
          <button type="button" className="jump-latest" onClick={() => scrollToEnd(true)}>
            <ArrowDown size={15} aria-hidden="true" />
            Jump to latest{unseen > 0 ? ` · ${unseen} new` : ""}
          </button>
        </div>
      )}
    </section>
  );
}
